package com.bizhub.bos.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.Process
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.util.Base64
import android.webkit.CookieManager
import android.webkit.WebStorage
import com.getcapacitor.JSObject
import com.getcapacitor.PermissionState
import com.getcapacitor.Plugin
import com.getcapacitor.annotation.CapacitorPlugin
import com.getcapacitor.annotation.Permission
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.SocketTimeoutException
import java.net.URL
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import javax.net.ssl.HttpsURLConnection
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * Lightweight SharedPreferences store for the public bound enterprise HTTPS origin.
 * Session cookies are persisted natively by Android WebView CookieManager (flushed in MainActivity.onPause).
 */
internal object BizHubWorkspaceStore {
    private const val PREFS_NAME = "com.bizhub.bos.mobile.prefs"
    private const val LEGACY_VAULT_PREFS_NAME = "com.bizhub.bos.mobile.vault"
    private const val KEY_WORKSPACE_ORIGIN = "workspace_origin"

    fun readOrigin(context: Context): String? {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val stored = prefs.getString(KEY_WORKSPACE_ORIGIN, null)
        if (!stored.isNullOrEmpty()) return stored
        // Legacy vault stored encrypted ciphertext; if an older build wrote plain HTTPS origin, migrate smoothly.
        val legacy = context.getSharedPreferences(LEGACY_VAULT_PREFS_NAME, Context.MODE_PRIVATE)
            .getString(KEY_WORKSPACE_ORIGIN, null)
        val migrated = legacy?.let { BizHubAndroidOriginPolicy.validateHttpsOrigin(it) }
        if (migrated != null) {
            writeOrigin(context, migrated)
            context.getSharedPreferences(LEGACY_VAULT_PREFS_NAME, Context.MODE_PRIVATE).edit().clear().apply()
        }
        return migrated
    }

    fun writeOrigin(context: Context, value: String?) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        if (value.isNullOrEmpty()) {
            prefs.edit().remove(KEY_WORKSPACE_ORIGIN).apply()
        } else {
            prefs.edit().putString(KEY_WORKSPACE_ORIGIN, value).apply()
        }
    }

    fun clear(context: Context) {
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit().remove(KEY_WORKSPACE_ORIGIN).apply()
        context.getSharedPreferences(LEGACY_VAULT_PREFS_NAME, Context.MODE_PRIVATE).edit().clear().apply()
    }
}

/**
 * Single-origin allowlist policy for Android WebView navigation and native bridge binding.
 */
internal object BizHubAndroidOriginPolicy {
    const val LOCAL_SHELL_ORIGIN = "https://localhost"
    const val LOCAL_SHELL_URL = "https://localhost/index.html"
    const val LOCAL_OFFLINE_URL = "https://localhost/index.html?offline=1"
    const val MOBILE_ENTRY_PATH = "/app/mobile"
    const val LOGOUT_PATH = "/api/method/logout"

    fun validateHttpsOrigin(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty() || trimmed.length > 300) return null
        val uri = try {
            Uri.parse(trimmed)
        } catch (_: Exception) {
            return null
        }
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase() ?: return null
        if (scheme != "https" || !host.contains(".") || !uri.userInfo.isNullOrEmpty() || uri.query != null || uri.fragment != null) {
            return null
        }
        val portPart = if (uri.port > 0 && uri.port != 443) ":${uri.port}" else ""
        return "https://$host$portPart"
    }

    fun currentBoundOrigin(context: Context): String {
        val saved = BizHubWorkspaceStore.readOrigin(context) ?: return ""
        return validateHttpsOrigin(saved) ?: ""
    }

    fun canonicalOrigin(uri: Uri?): String? {
        if (uri == null || !uri.userInfo.isNullOrEmpty()) return null
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase() ?: return null
        if (host.isEmpty()) return null
        return when (scheme) {
            "https" -> {
                val portPart = if (uri.port > 0 && uri.port != 443) ":${uri.port}" else ""
                "https://$host$portPart"
            }
            "http" -> {
                val portPart = if (uri.port > 0 && uri.port != 80) ":${uri.port}" else ""
                "http://$host$portPart"
            }
            else -> null
        }
    }

    fun isTrustedBridgeOrigin(origin: String?, boundOrigin: String): Boolean {
        if (origin.isNullOrEmpty()) return false
        if (origin == LOCAL_SHELL_ORIGIN) return true
        if (boundOrigin.isNotEmpty() && origin == boundOrigin) return true
        return false
    }

    fun allowedOriginRules(context: Context): Set<String> {
        val bound = currentBoundOrigin(context)
        return if (bound.isNotEmpty()) {
            setOf(LOCAL_SHELL_ORIGIN, bound)
        } else {
            setOf(LOCAL_SHELL_ORIGIN)
        }
    }

    fun mobileWorkspaceUrl(origin: String): String? {
        val clean = validateHttpsOrigin(origin) ?: return null
        return "$clean$MOBILE_ENTRY_PATH"
    }

    fun validateExactHttpsEndpointUrl(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty() || trimmed.length > 500) return null
        val uri = try {
            Uri.parse(trimmed)
        } catch (_: Exception) {
            return null
        }
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase() ?: return null
        if (scheme != "https" || !host.contains(".") || !uri.userInfo.isNullOrEmpty() || uri.query != null || uri.fragment != null) {
            return null
        }
        return URL(trimmed).toString()
    }

    fun bundledAccountDirectoryResolveUrl(context: Context): Pair<String?, String?> {
        val jsonText = try {
            context.assets.open("public/config/account-directory.json").bufferedReader(Charsets.UTF_8).use { it.readText() }
        } catch (_: Exception) {
            return Pair(null, "desktop_account_directory_shape_invalid")
        }
        val json = try {
            JSONObject(jsonText)
        } catch (_: Exception) {
            return Pair(null, "desktop_account_directory_shape_invalid")
        }
        if (json.optString("schema_version", "") != "bizhub.desktop-account-directory.v1") {
            return Pair(null, "desktop_account_directory_schema_invalid")
        }
        if (json.isNull("resolve_url")) {
            return Pair(null, "desktop_account_directory_not_configured")
        }
        val validUrl = validateExactHttpsEndpointUrl(json.optString("resolve_url", ""))
            ?: return Pair(null, "desktop_account_directory_url_invalid")
        return Pair(validUrl, null)
    }
}

/**
 * Native HTTPS relay for account-directory lookup (avoids WebView CORS restrictions from the local shell).
 */
internal object BizHubAndroidDirectoryRelay {
    fun resolveAccountDirectoryBlocking(
        context: Context,
        requestedUrl: String,
        bodyText: String
    ): Pair<Boolean, JSObject> {
        val (bundledUrl, configErr) = BizHubAndroidOriginPolicy.bundledAccountDirectoryResolveUrl(context)
        if (bundledUrl == null) {
            return Pair(false, JSObject().put("errorCode", configErr ?: "desktop_account_directory_url_invalid"))
        }
        val trimmedRequested = requestedUrl.trim()
        if (trimmedRequested.isNotEmpty()) {
            val normalizedRequested = BizHubAndroidOriginPolicy.validateExactHttpsEndpointUrl(trimmedRequested)
            if (normalizedRequested == null || normalizedRequested != bundledUrl) {
                return Pair(false, JSObject().put("errorCode", "desktop_account_directory_url_invalid"))
            }
        }
        val reqBytes = bodyText.toByteArray(Charsets.UTF_8)
        if (reqBytes.isEmpty() || reqBytes.size > 4_096) {
            return Pair(false, JSObject().put("errorCode", "desktop_account_id_invalid"))
        }

        var conn: HttpsURLConnection? = null
        val maxBytes = 64 * 1024 + 1
        try {
            conn = (URL(bundledUrl).openConnection() as HttpsURLConnection).apply {
                requestMethod = "POST"
                instanceFollowRedirects = false
                connectTimeout = 10_000
                readTimeout = 10_000
                doOutput = true
                useCaches = false
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Accept", "application/json")
            }
            conn.outputStream.use { it.write(reqBytes) }
            val status = conn.responseCode
            val stream = try {
                if (status in 200..299) conn.inputStream else conn.errorStream
            } catch (_: Exception) {
                null
            }
            val buf = ByteArrayOutputStream()
            if (stream != null) {
                stream.use { input ->
                    val chunk = ByteArray(4_096)
                    while (true) {
                        val read = input.read(chunk)
                        if (read <= 0) break
                        buf.write(chunk, 0, read)
                        if (buf.size() > maxBytes) {
                            return Pair(false, JSObject().put("errorCode", "desktop_account_directory_response_size_invalid"))
                        }
                    }
                }
            }
            val responseText = buf.toString(Charsets.UTF_8.name())
            return Pair(
                true,
                JSObject()
                    .put("status", status)
                    .put("bodyText", responseText)
            )
        } catch (_: SocketTimeoutException) {
            return Pair(false, JSObject().put("errorCode", "desktop_account_directory_timeout"))
        } catch (_: Exception) {
            return Pair(false, JSObject().put("errorCode", "desktop_account_directory_unreachable"))
        } finally {
            conn?.disconnect()
        }
    }
}

/**
 * 150ms (4,800-byte) circular PCM buffer for 16kHz mono 16-bit S16LE pre-roll audio.
 */
internal class BizHubPcmRingBuffer(capacityBytes: Int = 4_800) {
    private val capacity = max(2, capacityBytes - (capacityBytes % 2))
    private val storage = ByteArray(capacity)
    private var writeCursor = 0
    private var filledCount = 0

    fun clear() {
        writeCursor = 0
        filledCount = 0
    }

    fun write(data: ByteArray, length: Int) {
        val aligned = min(length, data.size) - (min(length, data.size) % 2)
        if (aligned <= 0) return

        if (aligned >= capacity) {
            System.arraycopy(data, aligned - capacity, storage, 0, capacity)
            writeCursor = 0
            filledCount = capacity
            return
        }

        val firstSpan = min(aligned, capacity - writeCursor)
        System.arraycopy(data, 0, storage, writeCursor, firstSpan)
        val secondSpan = aligned - firstSpan
        if (secondSpan > 0) {
            System.arraycopy(data, firstSpan, storage, 0, secondSpan)
        }
        writeCursor = (writeCursor + aligned) % capacity
        filledCount = min(capacity, filledCount + aligned)
    }

    fun drain(): ByteArray {
        if (filledCount == 0) return ByteArray(0)
        val out = ByteArray(filledCount)
        if (filledCount < capacity) {
            System.arraycopy(storage, 0, out, 0, filledCount)
        } else {
            val firstPart = capacity - writeCursor
            System.arraycopy(storage, writeCursor, out, 0, firstPart)
            if (writeCursor > 0) {
                System.arraycopy(storage, 0, out, firstPart, writeCursor)
            }
        }
        writeCursor = 0
        filledCount = 0
        return out
    }
}

@CapacitorPlugin(
    name = "BizHubNative",
    permissions = [
        Permission(strings = [Manifest.permission.RECORD_AUDIO], alias = "microphone")
    ]
)
class BizHubNativePlugin : Plugin() {

    private enum class CaptureState {
        IDLE,
        WARMED,
        STREAMING
    }

    companion object {
        private const val SAMPLE_RATE = 16_000
        private const val PRE_ROLL_BYTES = 4_800 // 150ms @ 16kHz 1ch S16LE
        private const val CHUNK_BYTES = 3_200    // 100ms @ 16kHz 1ch S16LE
        private const val READ_SLICE_BYTES = 640 // 20ms low-latency read slice
        private const val WARM_HOLD_MS = 15_000L // 15s rapid follow-up warm hold window
    }

    internal var hostActivity: MainActivity? = null
    internal var directChunkSink: ((String, Int) -> Unit)? = null

    private val mainHandler = Handler(Looper.getMainLooper())
    private val networkExecutor = Executors.newCachedThreadPool { r ->
        Thread(r, "BizHubAuthWorker").apply { isDaemon = true }
    }

    // Single serial executor: ALL PCM ring-buffer writes, chunk slicing, emitPcmChunk calls,
    // stop tail flushes, and 15s warm-hold expiry run strictly in FIFO order on this one thread.
    private val audioExecutor: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { r ->
        Thread(r, "BizHubAudioSerialQueue").apply { isDaemon = true }
    }

    // State below is accessed exclusively on `audioExecutor`
    private val ringBuffer = BizHubPcmRingBuffer(PRE_ROLL_BYTES)
    private val pendingStream = ByteArrayOutputStream(CHUNK_BYTES * 2)
    private var captureState: CaptureState = CaptureState.IDLE
    private var activeRecorder: AudioRecord? = null
    private var captureThread: Thread? = null
    private var warmHoldFuture: ScheduledFuture<*>? = null

    @Volatile
    private var readerLoopRunning: Boolean = false

    private var pendingDirectStartCallback: ((String?) -> Unit)? = null

    override fun handleOnPause() {
        super.handleOnPause()
        releaseAudioInternalSync()
    }

    override fun handleOnDestroy() {
        releaseAudioInternalSync()
        super.handleOnDestroy()
    }

    // MARK: - Direct Bridge Workspace & Directory Methods

    private fun refreshAllowedBridgeBindingsSync() {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            hostActivity?.refreshAllowedBridgeBindings()
            return
        }
        val latch = CountDownLatch(1)
        mainHandler.post {
            try {
                hostActivity?.refreshAllowedBridgeBindings()
            } finally {
                latch.countDown()
            }
        }
        try {
            latch.await(1_000, TimeUnit.MILLISECONDS)
        } catch (_: InterruptedException) {
        }
    }

    internal fun setWorkspaceOriginInternal(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) {
            BizHubWorkspaceStore.clear(context)
            refreshAllowedBridgeBindingsSync()
            return ""
        }
        val validated = BizHubAndroidOriginPolicy.validateHttpsOrigin(trimmed) ?: return null
        BizHubWorkspaceStore.writeOrigin(context, validated)
        refreshAllowedBridgeBindingsSync()
        return validated
    }

    internal fun resolveAccountDirectoryInternal(
        requestedUrl: String,
        bodyText: String,
        onComplete: (Boolean, JSObject) -> Unit
    ) {
        networkExecutor.execute {
            val (ok, payload) = BizHubAndroidDirectoryRelay.resolveAccountDirectoryBlocking(
                context,
                requestedUrl,
                bodyText
            )
            mainHandler.post { onComplete(ok, payload) }
        }
    }

    internal fun reconnectWorkspaceInternal(onComplete: (Boolean) -> Unit) {
        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(context)
        val targetUrl = BizHubAndroidOriginPolicy.mobileWorkspaceUrl(boundOrigin)
        if (boundOrigin.isEmpty() || targetUrl == null) {
            onComplete(false)
            return
        }
        mainHandler.post {
            hostActivity?.refreshAllowedBridgeBindings()
            bridge?.webView?.loadUrl(targetUrl)
            onComplete(true)
        }
    }

    internal fun performWorkspaceSwitchInternal(onComplete: () -> Unit) {
        releaseAudioInternalSync()
        BizHubWorkspaceStore.clear(context)
        mainHandler.post {
            hostActivity?.refreshAllowedBridgeBindings()
            val cm = CookieManager.getInstance()
            cm.removeAllCookies {
                cm.flush()
                WebStorage.getInstance().deleteAllData()
                onComplete()
            }
        }
    }

    // MARK: - 16kHz S16LE Voice Capture (Single-Thread Serial Executor + 15s Short Warm Hold)

    internal fun voiceStartFromDirectBridge(onComplete: (String?) -> Unit) {
        triggerHaptic("light")
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            val host = activity
            if (host != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                pendingDirectStartCallback = onComplete
                host.requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 4102)
                return
            }
            onComplete("voice_permission_denied")
            return
        }
        startStreamingOnSerialExecutor(onComplete)
    }

    internal fun onDirectBridgePermissionResult(granted: Boolean) {
        val cb = pendingDirectStartCallback ?: return
        pendingDirectStartCallback = null
        if (!granted) {
            cb("voice_permission_denied")
            return
        }
        startStreamingOnSerialExecutor(cb)
    }

    private fun startStreamingOnSerialExecutor(onComplete: (String?) -> Unit) {
        audioExecutor.execute {
            cancelWarmHoldTimerOnExecutor()
            val wasWarmed = (captureState == CaptureState.WARMED)
            if (!ensureCaptureStartedOnExecutor()) {
                mainHandler.post { onComplete("voice_engine_failed") }
                return@execute
            }
            val preRoll = if (wasWarmed) ringBuffer.drain() else ByteArray(0)
            ringBuffer.clear()
            pendingStream.reset()
            if (preRoll.isNotEmpty()) {
                pendingStream.write(preRoll)
            }
            captureState = CaptureState.STREAMING
            drainAndEmitFullChunksOnExecutor()
            mainHandler.post { onComplete(null) }
        }
    }

    internal fun voiceStopInternal(onComplete: () -> Unit) {
        triggerHaptic("medium")
        audioExecutor.execute {
            if (captureState == CaptureState.STREAMING) {
                drainAndEmitFullChunksOnExecutor()
                val rem = pendingStream.toByteArray()
                val aligned = rem.size - (rem.size % 2)
                if (aligned > 0) {
                    emitPcmChunkOnExecutor(rem.copyOfRange(0, aligned))
                }
                pendingStream.reset()
                ringBuffer.clear()
                captureState = CaptureState.WARMED
                scheduleWarmHoldExpiryOnExecutor()
            }
            mainHandler.post { onComplete() }
        }
    }

    private fun cancelWarmHoldTimerOnExecutor() {
        warmHoldFuture?.cancel(false)
        warmHoldFuture = null
    }

    private fun scheduleWarmHoldExpiryOnExecutor() {
        cancelWarmHoldTimerOnExecutor()
        warmHoldFuture = audioExecutor.schedule({
            warmHoldFuture = null
            if (captureState != CaptureState.STREAMING) {
                teardownRecorderOnExecutor()
            }
        }, WARM_HOLD_MS, TimeUnit.MILLISECONDS)
    }

    @SuppressLint("MissingPermission")
    private fun ensureCaptureStartedOnExecutor(): Boolean {
        val current = activeRecorder
        if (readerLoopRunning && current != null && current.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
            if (captureState == CaptureState.IDLE) {
                captureState = CaptureState.WARMED
            }
            return true
        }
        teardownRecorderOnExecutor()

        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        if (minBuf <= 0) return false
        val bufferSize = max(minBuf * 2, PRE_ROLL_BYTES * 2)

        return try {
            val recorder = AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufferSize
            )
            if (recorder.state != AudioRecord.STATE_INITIALIZED) {
                recorder.release()
                return false
            }
            recorder.startRecording()
            ringBuffer.clear()
            pendingStream.reset()
            activeRecorder = recorder
            readerLoopRunning = true
            captureState = CaptureState.WARMED

            val worker = Thread({
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
                val slice = ByteArray(READ_SLICE_BYTES)
                while (readerLoopRunning) {
                    val readBytes = try {
                        recorder.read(slice, 0, slice.size)
                    } catch (_: Exception) {
                        -1
                    }
                    if (readBytes <= 0) continue
                    val aligned = readBytes - (readBytes % 2)
                    if (aligned <= 0) continue
                    val pcmCopy = slice.copyOf(aligned)
                    audioExecutor.execute {
                        processRecordedSliceOnExecutor(recorder, pcmCopy)
                    }
                }
            }, "BizHubAudioRecordReader")
            worker.isDaemon = true
            captureThread = worker
            worker.start()
            true
        } catch (_: Exception) {
            teardownRecorderOnExecutor()
            false
        }
    }

    private fun processRecordedSliceOnExecutor(sourceRecorder: AudioRecord, pcmSlice: ByteArray) {
        if (sourceRecorder !== activeRecorder || captureState == CaptureState.IDLE) {
            return
        }
        when (captureState) {
            CaptureState.WARMED -> ringBuffer.write(pcmSlice, pcmSlice.size)
            CaptureState.STREAMING -> {
                pendingStream.write(pcmSlice, 0, pcmSlice.size)
                drainAndEmitFullChunksOnExecutor()
            }
            CaptureState.IDLE -> {}
        }
    }

    private fun drainAndEmitFullChunksOnExecutor() {
        val current = pendingStream.toByteArray()
        if (current.size < CHUNK_BYTES) return
        var offset = 0
        while (offset + CHUNK_BYTES <= current.size) {
            emitPcmChunkOnExecutor(current.copyOfRange(offset, offset + CHUNK_BYTES))
            offset += CHUNK_BYTES
        }
        pendingStream.reset()
        if (offset < current.size) {
            pendingStream.write(current, offset, current.size - offset)
        }
    }

    private fun emitPcmChunkOnExecutor(chunk: ByteArray) {
        val rms = computeRms0To100(chunk)
        val b64 = Base64.encodeToString(chunk, Base64.NO_WRAP)
        directChunkSink?.invoke(b64, rms)
    }

    internal fun releaseAudioInternalSync() {
        readerLoopRunning = false
        val latch = CountDownLatch(1)
        audioExecutor.execute {
            try {
                teardownRecorderOnExecutor()
            } finally {
                latch.countDown()
            }
        }
        try {
            latch.await(350, TimeUnit.MILLISECONDS)
        } catch (_: InterruptedException) {
        }
    }

    private fun teardownRecorderOnExecutor() {
        cancelWarmHoldTimerOnExecutor()
        readerLoopRunning = false
        val thread = captureThread
        captureThread = null
        val recorder = activeRecorder
        activeRecorder = null
        if (recorder != null) {
            try {
                if (recorder.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    recorder.stop()
                }
            } catch (_: Exception) {
            }
            try {
                recorder.release()
            } catch (_: Exception) {
            }
        }
        if (thread != null && thread !== Thread.currentThread()) {
            try {
                thread.join(120)
            } catch (_: InterruptedException) {
            }
        }
        ringBuffer.clear()
        pendingStream.reset()
        captureState = CaptureState.IDLE
    }

    internal fun triggerHaptic(style: String) {
        val vibrator: Vibrator? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val mgr = context.getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as? VibratorManager
            mgr?.defaultVibrator
        } else {
            @Suppress("DEPRECATION")
            context.getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator
        }
        if (vibrator == null || !vibrator.hasVibrator()) return

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val effect = when (style) {
                "warning" -> VibrationEffect.createWaveform(longArrayOf(0, 18, 40, 26), -1)
                "medium" -> VibrationEffect.createOneShot(20, VibrationEffect.DEFAULT_AMPLITUDE)
                else -> VibrationEffect.createOneShot(10, 90)
            }
            vibrator.vibrate(effect)
        } else {
            @Suppress("DEPRECATION")
            vibrator.vibrate(if (style == "medium") 20L else 10L)
        }
    }

    private fun computeRms0To100(pcm: ByteArray): Int {
        val samples = pcm.size / 2
        if (samples == 0) return 0
        val buf = ByteBuffer.wrap(pcm, 0, samples * 2).order(ByteOrder.LITTLE_ENDIAN)
        var sumSq = 0.0
        for (i in 0 until samples) {
            val s = buf.short.toDouble() / 32_768.0
            sumSq += s * s
        }
        val rms = sqrt(sumSq / samples.toDouble())
        return min(100, max(0, (rms * 320.0).roundToInt()))
    }
}
