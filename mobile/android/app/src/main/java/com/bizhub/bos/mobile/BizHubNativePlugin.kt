package com.bizhub.bos.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.net.Uri
import android.os.Build
import android.os.Process
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import android.webkit.CookieManager
import android.webkit.WebStorage
import com.getcapacitor.JSObject
import com.getcapacitor.PermissionState
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin
import com.getcapacitor.annotation.Permission
import com.getcapacitor.annotation.PermissionCallback
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * Hardware-backed Android Keystore AES-256-GCM vault for workspace origin and session token.
 */
internal object BizHubKeystoreVault {
    private const val ANDROID_KEYSTORE = "AndroidKeyStore"
    private const val KEY_ALIAS = "bizhub_bos_mobile_master_key"
    private const val PREFS_NAME = "com.bizhub.bos.mobile.vault"
    private const val GCM_TAG_BITS = 128

    const val KEY_WORKSPACE_ORIGIN = "workspace_origin"
    const val KEY_AUTH_TOKEN = "auth_token"

    private fun getOrCreateSecretKey(): SecretKey {
        val keyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = keyStore.getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry
        if (existing != null) return existing.secretKey

        val keyGenerator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        keyGenerator.init(spec)
        return keyGenerator.generateKey()
    }

    fun readString(context: Context, key: String): String? {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val encoded = prefs.getString(key, null) ?: return null
        return try {
            val combined = Base64.decode(encoded, Base64.NO_WRAP)
            if (combined.size <= 12) return null
            val iv = combined.copyOfRange(0, 12)
            val cipherBytes = combined.copyOfRange(12, combined.size)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateSecretKey(), GCMParameterSpec(GCM_TAG_BITS, iv))
            String(cipher.doFinal(cipherBytes), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    fun writeString(context: Context, key: String, value: String?) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        if (value.isNullOrEmpty()) {
            prefs.edit().remove(key).apply()
            return
        }
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateSecretKey())
        val iv = cipher.iv
        val cipherBytes = cipher.doFinal(value.toByteArray(Charsets.UTF_8))
        val combined = ByteArray(iv.size + cipherBytes.size)
        System.arraycopy(iv, 0, combined, 0, iv.size)
        System.arraycopy(cipherBytes, 0, combined, iv.size, cipherBytes.size)
        prefs.edit().putString(key, Base64.encodeToString(combined, Base64.NO_WRAP)).apply()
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
    }

    private val audioLock = Any()
    private val ringBuffer = BizHubPcmRingBuffer(PRE_ROLL_BYTES)
    private val pendingStream = ByteArrayOutputStream(CHUNK_BYTES * 2)

    @Volatile
    private var captureState: CaptureState = CaptureState.IDLE

    @Volatile
    private var captureRunning: Boolean = false
    private var audioRecord: AudioRecord? = null
    private var captureThread: Thread? = null

    override fun handleOnPause() {
        super.handleOnPause()
        // Automatically release AudioRecord when app enters background
        releaseAudioInternal()
    }

    override fun handleOnDestroy() {
        releaseAudioInternal()
        super.handleOnDestroy()
    }

    @PluginMethod
    fun getWorkspaceOrigin(call: PluginCall) {
        val origin = BizHubKeystoreVault.readString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN) ?: ""
        call.resolve(JSObject().put("origin", origin))
    }

    @PluginMethod
    fun setWorkspaceOrigin(call: PluginCall) {
        val raw = (call.getString("origin") ?: "").trim()
        if (raw.isNotEmpty()) {
            val validated = validateHttpsOrigin(raw)
            if (validated == null) {
                call.reject("Invalid HTTPS workspace origin", "mobile_workspace_url_invalid")
                return
            }
            BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN, validated)
            call.resolve(JSObject().put("origin", validated))
        } else {
            BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN, null)
            call.resolve(JSObject().put("origin", ""))
        }
    }

    @PluginMethod
    fun getAuthToken(call: PluginCall) {
        val token = BizHubKeystoreVault.readString(context, BizHubKeystoreVault.KEY_AUTH_TOKEN)
        val res = JSObject()
        if (!token.isNullOrEmpty()) {
            res.put("token", token)
        } else {
            res.put("token", JSObject.NULL)
        }
        call.resolve(res)
    }

    @PluginMethod
    fun setAuthToken(call: PluginCall) {
        val token = call.getString("token")
        BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_AUTH_TOKEN, token)
        call.resolve()
    }

    @PluginMethod
    fun haptic(call: PluginCall) {
        val style = (call.getString("style") ?: "light").lowercase()
        triggerHaptic(style)
        call.resolve()
    }

    @PluginMethod
    fun switchWorkspace(call: PluginCall) {
        releaseAudioInternal()
        BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_AUTH_TOKEN, null)
        BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN, null)
        activity?.runOnUiThread {
            CookieManager.getInstance().removeAllCookies(null)
            CookieManager.getInstance().flush()
            WebStorage.getInstance().deleteAllData()
            call.resolve()
        } ?: call.resolve()
    }

    @PluginMethod
    fun voiceWarmup(call: PluginCall) {
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            requestPermissionForAlias("microphone", call, "onWarmupPermissionResult")
            return
        }
        val ok = ensureCaptureStarted()
        call.resolve(JSObject().put("ok", ok))
    }

    @PermissionCallback
    private fun onWarmupPermissionResult(call: PluginCall) {
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            call.resolve(JSObject().put("ok", false))
            return
        }
        val ok = ensureCaptureStarted()
        call.resolve(JSObject().put("ok", ok))
    }

    @PluginMethod
    fun voiceStart(call: PluginCall) {
        triggerHaptic("light")
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            requestPermissionForAlias("microphone", call, "onStartPermissionResult")
            return
        }
        startStreamingFromWarmBuffer(call)
    }

    @PermissionCallback
    private fun onStartPermissionResult(call: PluginCall) {
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            call.reject("Microphone permission denied", "voice_permission_denied")
            return
        }
        startStreamingFromWarmBuffer(call)
    }

    private fun startStreamingFromWarmBuffer(call: PluginCall) {
        if (!ensureCaptureStarted()) {
            call.reject("Failed to initialize AudioRecord", "voice_engine_failed")
            return
        }
        val chunksToEmit = mutableListOf<ByteArray>()
        synchronized(audioLock) {
            val preRoll = ringBuffer.drain()
            pendingStream.reset()
            if (preRoll.isNotEmpty()) {
                pendingStream.write(preRoll)
            }
            captureState = CaptureState.STREAMING
            drainFullChunksLocked(chunksToEmit)
        }
        for (chunk in chunksToEmit) {
            emitPcmChunk(chunk)
        }
        call.resolve()
    }

    @PluginMethod
    fun voiceStop(call: PluginCall) {
        triggerHaptic("medium")
        val chunksToEmit = mutableListOf<ByteArray>()
        synchronized(audioLock) {
            if (captureState == CaptureState.STREAMING) {
                drainFullChunksLocked(chunksToEmit)
                val rem = pendingStream.toByteArray()
                val aligned = rem.size - (rem.size % 2)
                if (aligned > 0) {
                    chunksToEmit.add(rem.copyOfRange(0, aligned))
                }
                pendingStream.reset()
                ringBuffer.clear()
                captureState = CaptureState.WARMED
            }
        }
        for (chunk in chunksToEmit) {
            emitPcmChunk(chunk)
        }
        call.resolve()
    }

    @PluginMethod
    fun voiceRelease(call: PluginCall) {
        releaseAudioInternal()
        call.resolve()
    }

    @SuppressLint("MissingPermission")
    private fun ensureCaptureStarted(): Boolean {
        synchronized(audioLock) {
            if (captureRunning && audioRecord?.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                if (captureState == CaptureState.IDLE) captureState = CaptureState.WARMED
                return true
            }
        }
        releaseAudioInternal()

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
            synchronized(audioLock) {
                ringBuffer.clear()
                pendingStream.reset()
                audioRecord = recorder
                captureRunning = true
                captureState = CaptureState.WARMED
            }

            val worker = Thread({
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
                val slice = ByteArray(READ_SLICE_BYTES)
                while (captureRunning) {
                    val readBytes = try {
                        recorder.read(slice, 0, slice.size)
                    } catch (_: Exception) {
                        -1
                    }
                    if (readBytes <= 0) continue

                    val chunksToEmit = mutableListOf<ByteArray>()
                    synchronized(audioLock) {
                        when (captureState) {
                            CaptureState.WARMED -> ringBuffer.write(slice, readBytes)
                            CaptureState.STREAMING -> {
                                val aligned = readBytes - (readBytes % 2)
                                if (aligned > 0) {
                                    pendingStream.write(slice, 0, aligned)
                                    drainFullChunksLocked(chunksToEmit)
                                }
                            }
                            CaptureState.IDLE -> {}
                        }
                    }
                    for (chunk in chunksToEmit) {
                        emitPcmChunk(chunk)
                    }
                }
            }, "BizHubAudioRecordThread")
            worker.isDaemon = true
            captureThread = worker
            worker.start()
            true
        } catch (_: Exception) {
            releaseAudioInternal()
            false
        }
    }

    private fun drainFullChunksLocked(out: MutableList<ByteArray>) {
        val current = pendingStream.toByteArray()
        if (current.size < CHUNK_BYTES) return
        var offset = 0
        while (offset + CHUNK_BYTES <= current.size) {
            out.add(current.copyOfRange(offset, offset + CHUNK_BYTES))
            offset += CHUNK_BYTES
        }
        pendingStream.reset()
        if (offset < current.size) {
            pendingStream.write(current, offset, current.size - offset)
        }
    }

    private fun emitPcmChunk(chunk: ByteArray) {
        val rms = computeRms0To100(chunk)
        val b64 = Base64.encodeToString(chunk, Base64.NO_WRAP)
        val payload = JSObject()
            .put("pcmBase64", b64)
            .put("rms", rms)
            .put("byteLength", chunk.size)
        notifyListeners("voicePcmChunk", payload)
    }

    private fun releaseAudioInternal() {
        captureRunning = false
        val thread = captureThread
        captureThread = null
        if (thread != null && thread !== Thread.currentThread()) {
            try {
                thread.join(250)
            } catch (_: InterruptedException) {
            }
        }
        synchronized(audioLock) {
            val recorder = audioRecord
            audioRecord = null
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
            ringBuffer.clear()
            pendingStream.reset()
            captureState = CaptureState.IDLE
        }
    }

    private fun triggerHaptic(style: String) {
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

    private fun validateHttpsOrigin(raw: String): String? {
        if (raw.length > 300) return null
        val uri = try {
            Uri.parse(raw)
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
}
