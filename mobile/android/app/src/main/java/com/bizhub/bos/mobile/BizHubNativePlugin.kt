package com.bizhub.bos.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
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
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.KeyStore
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import javax.net.ssl.HttpsURLConnection
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * Hardware-backed Android Keystore AES-256-GCM vault for bound workspace HTTPS origin and ERPNext `sid`.
 */
internal object BizHubKeystoreVault {
    private const val ANDROID_KEYSTORE = "AndroidKeyStore"
    private const val KEY_ALIAS = "bizhub_bos_mobile_master_key"
    private const val PREFS_NAME = "com.bizhub.bos.mobile.vault"
    private const val GCM_TAG_BITS = 128

    const val KEY_WORKSPACE_ORIGIN = "workspace_origin"
    const val KEY_SESSION_SID = "workspace_sid"
    private const val LEGACY_KEY_AUTH_TOKEN = "auth_token"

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

    fun clearWorkspaceCredentials(context: Context) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit()
            .remove(KEY_SESSION_SID)
            .remove(KEY_WORKSPACE_ORIGIN)
            .remove(LEGACY_KEY_AUTH_TOKEN)
            .apply()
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
    const val LOGIN_PATH = "/api/method/login"
    const val PROBE_PATH = "/api/method/bizhub_erp.api.desktop_boot"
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
        val saved = BizHubKeystoreVault.readString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN) ?: return ""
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
 * Native ERPNext login (`POST /api/method/login`) + session probe (`GET /api/method/bizhub_erp.api.desktop_boot`)
 * and WebView `CookieManager` `sid` seeder.
 */
internal object BizHubAndroidAuthenticator {
    private fun classifyStatus(status: Int): String = when (status) {
        401, 403 -> "mobile_login_invalid_credentials"
        429 -> "mobile_login_rate_limited"
        else -> "mobile_login_server_unreachable"
    }

    private fun extractSidFromHeaders(headers: Map<String?, List<String>>): String? {
        var latestSid: String? = null
        val sidRegex = Regex("""(?:^|[\r\n]|,\s*(?=[A-Za-z0-9_-]+=))sid=([^;\r\n,\s]+)""", RegexOption.IGNORE_CASE)
        for ((key, values) in headers) {
            if (key == null || !key.equals("set-cookie", ignoreCase = true)) continue
            for (line in values) {
                if (line.contains("max-age=0", ignoreCase = true)) continue
                for (match in sidRegex.findAll(line)) {
                    val candidate = match.groupValues.getOrNull(1)?.trim().orEmpty()
                    if (candidate.isNotEmpty()
                        && !candidate.equals("guest", ignoreCase = true)
                        && !candidate.equals("deleted", ignoreCase = true)
                    ) {
                        latestSid = candidate
                    }
                }
            }
        }
        return latestSid
    }

    private fun readBody(conn: HttpURLConnection): String {
        val stream = try {
            if (conn.responseCode in 200..299) conn.inputStream else conn.errorStream
        } catch (_: Exception) {
            null
        } ?: return ""
        return stream.bufferedReader(Charsets.UTF_8).use { it.readText() }
    }

    fun authenticateBlocking(origin: String, accountId: String, password: String): Pair<JSObject, String?> {
        val cleanOrigin = BizHubAndroidOriginPolicy.validateHttpsOrigin(origin)
            ?: return Pair(JSObject().put("ok", false).put("status", 0).put("errorCode", "mobile_workspace_url_invalid"), null)
        val cleanUser = accountId.trim()
        if (cleanUser.isEmpty() || cleanUser.length > 256) {
            return Pair(JSObject().put("ok", false).put("status", 0).put("errorCode", "desktop_account_id_invalid"), null)
        }
        if (password.isEmpty() || password.length > 1024) {
            return Pair(JSObject().put("ok", false).put("status", 0).put("errorCode", "mobile_login_password_required"), null)
        }

        var loginConn: HttpsURLConnection? = null
        val sid: String
        val fullName: String
        try {
            loginConn = (URL("$cleanOrigin${BizHubAndroidOriginPolicy.LOGIN_PATH}").openConnection() as HttpsURLConnection).apply {
                requestMethod = "POST"
                instanceFollowRedirects = false
                connectTimeout = 15_000
                readTimeout = 15_000
                doOutput = true
                useCaches = false
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Accept", "application/json")
            }
            val reqJson = JSONObject().put("usr", cleanUser).put("pwd", password).toString()
            loginConn.outputStream.use { it.write(reqJson.toByteArray(Charsets.UTF_8)) }

            val status = loginConn.responseCode
            if (status !in 200..299) {
                return Pair(JSObject().put("ok", false).put("status", status).put("errorCode", classifyStatus(status)), null)
            }
            val loginJson = try {
                JSONObject(readBody(loginConn))
            } catch (_: Exception) {
                return Pair(JSObject().put("ok", false).put("status", status).put("errorCode", "mobile_login_server_unreachable"), null)
            }
            val extractedSid = extractSidFromHeaders(loginConn.headerFields)
                ?: return Pair(JSObject().put("ok", false).put("status", 401).put("errorCode", "mobile_login_invalid_credentials"), null)
            sid = extractedSid
            fullName = loginJson.optString("full_name", "").trim()
        } catch (_: Exception) {
            return Pair(JSObject().put("ok", false).put("status", 0).put("errorCode", "mobile_login_server_unreachable"), null)
        } finally {
            loginConn?.disconnect()
        }

        var probeConn: HttpsURLConnection? = null
        try {
            probeConn = (URL("$cleanOrigin${BizHubAndroidOriginPolicy.PROBE_PATH}").openConnection() as HttpsURLConnection).apply {
                requestMethod = "GET"
                instanceFollowRedirects = false
                connectTimeout = 15_000
                readTimeout = 15_000
                useCaches = false
                setRequestProperty("Accept", "application/json")
                setRequestProperty("Cookie", "sid=$sid")
            }
            val probeStatus = probeConn.responseCode
            if (probeStatus != 200) {
                return Pair(JSObject().put("ok", false).put("status", probeStatus).put("errorCode", classifyStatus(probeStatus)), null)
            }
            val probeJson = try {
                JSONObject(readBody(probeConn))
            } catch (_: Exception) {
                return Pair(JSObject().put("ok", false).put("status", probeStatus).put("errorCode", "mobile_login_server_unreachable"), null)
            }
            val verifiedUser = probeJson.optJSONObject("message")?.optString("user", "")?.trim().orEmpty()
            if (verifiedUser == "Guest") {
                return Pair(JSObject().put("ok", false).put("status", 401).put("errorCode", "mobile_login_invalid_credentials"), null)
            }
            if (verifiedUser.isEmpty()) {
                return Pair(JSObject().put("ok", false).put("status", probeStatus).put("errorCode", "mobile_login_server_unreachable"), null)
            }

            val accountName = (if (fullName.isNotEmpty()) fullName else verifiedUser).take(128)
            val okPayload = JSObject()
                .put("ok", true)
                .put("status", 200)
                .put("origin", cleanOrigin)
                .put("targetUrl", "$cleanOrigin${BizHubAndroidOriginPolicy.MOBILE_ENTRY_PATH}")
                .put("user", verifiedUser)
                .put("accountName", accountName)
                .put("navigated", true)
            return Pair(okPayload, sid)
        } catch (_: Exception) {
            return Pair(JSObject().put("ok", false).put("status", 0).put("errorCode", "mobile_login_server_unreachable"), null)
        } finally {
            probeConn?.disconnect()
        }
    }

    fun seedSessionCookieSync(origin: String, sid: String) {
        val cleanOrigin = BizHubAndroidOriginPolicy.validateHttpsOrigin(origin) ?: return
        if (sid.isEmpty()) return
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setCookie(cleanOrigin, "sid=$sid; Path=/; Secure; HttpOnly; SameSite=Lax")
        cm.flush()
    }

    fun sendBestEffortLogoutAsync(origin: String, sid: String?) {
        val cleanOrigin = BizHubAndroidOriginPolicy.validateHttpsOrigin(origin) ?: return
        Thread({
            var conn: HttpsURLConnection? = null
            try {
                conn = (URL("$cleanOrigin${BizHubAndroidOriginPolicy.LOGOUT_PATH}").openConnection() as HttpsURLConnection).apply {
                    requestMethod = "POST"
                    instanceFollowRedirects = false
                    connectTimeout = 4_000
                    readTimeout = 4_000
                    useCaches = false
                    setRequestProperty("Accept", "application/json")
                    if (!sid.isNullOrEmpty()) {
                        setRequestProperty("Cookie", "sid=$sid")
                    }
                }
                conn.responseCode
            } catch (_: Exception) {
            } finally {
                conn?.disconnect()
            }
        }, "BizHubLogoutWorker").apply { isDaemon = true }.start()
    }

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

    override fun shouldOverrideLoad(url: Uri): Boolean? {
        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(context)
        val navOrigin = BizHubAndroidOriginPolicy.canonicalOrigin(url)
        if (boundOrigin.isNotEmpty() && navOrigin == boundOrigin && url.path == BizHubAndroidOriginPolicy.LOGOUT_PATH) {
            performWorkspaceSwitchInternal {
                hostActivity?.navigateToLocalShell(offline = false)
            }
            return true
        }
        if (BizHubAndroidOriginPolicy.isTrustedBridgeOrigin(navOrigin, boundOrigin)) {
            return false
        }
        val scheme = url.scheme?.lowercase()
        if ((scheme == "https" || scheme == "http") && navOrigin != null) {
            try {
                activity?.startActivity(Intent(Intent.ACTION_VIEW, url))
            } catch (_: Exception) {
            }
        }
        return true
    }

    // MARK: - Workspace & Auth Methods

    @PluginMethod
    fun getWorkspaceOrigin(call: PluginCall) {
        call.resolve(JSObject().put("origin", BizHubAndroidOriginPolicy.currentBoundOrigin(context)))
    }

    @PluginMethod
    fun setWorkspaceOrigin(call: PluginCall) {
        val raw = (call.getString("origin") ?: "").trim()
        val updated = setWorkspaceOriginInternal(raw)
        if (updated == null) {
            call.reject("Invalid HTTPS workspace origin", "mobile_workspace_url_invalid")
            return
        }
        call.resolve(JSObject().put("origin", updated))
    }

    internal fun setWorkspaceOriginInternal(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) {
            BizHubKeystoreVault.clearWorkspaceCredentials(context)
            mainHandler.post { hostActivity?.refreshAllowedBridgeBindings() }
            return ""
        }
        val validated = BizHubAndroidOriginPolicy.validateHttpsOrigin(trimmed) ?: return null
        BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN, validated)
        // 网页自己绑定企业（扫码登录）时，登录凭证由企业网页种在 WebView 里；保险箱里若留着以前原生登录的旧凭证，
        // 下次打开 App 会被原样种回去、盖掉新登录，所以这里一并清掉。原生账号密码登录不走这里，自己写保险箱。
        BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_SESSION_SID, null)
        mainHandler.post { hostActivity?.refreshAllowedBridgeBindings() }
        return validated
    }

    @PluginMethod
    fun resolveAccountDirectory(call: PluginCall) {
        val currentUrl = bridge?.webView?.url
        val currentOrigin = if (!currentUrl.isNullOrEmpty()) {
            BizHubAndroidOriginPolicy.canonicalOrigin(Uri.parse(currentUrl))
        } else {
            null
        }
        if (currentOrigin != null && currentOrigin != BizHubAndroidOriginPolicy.LOCAL_SHELL_ORIGIN) {
            call.reject("native_bridge_origin_denied", "native_bridge_origin_denied")
            return
        }
        val requestedUrl = call.getString("url") ?: ""
        val bodyText = call.getString("body") ?: ""
        resolveAccountDirectoryInternal(requestedUrl, bodyText) { ok, payload ->
            if (ok) {
                call.resolve(payload)
            } else {
                val code = payload.optString("errorCode", "desktop_account_directory_unreachable")
                call.reject(code, code)
            }
        }
    }

    internal fun resolveAccountDirectoryInternal(
        requestedUrl: String,
        bodyText: String,
        onComplete: (Boolean, JSObject) -> Unit
    ) {
        networkExecutor.execute {
            val (ok, payload) = BizHubAndroidAuthenticator.resolveAccountDirectoryBlocking(
                context,
                requestedUrl,
                bodyText
            )
            mainHandler.post { onComplete(ok, payload) }
        }
    }

    @PluginMethod
    fun loginWorkspace(call: PluginCall) {
        val origin = call.getString("origin") ?: ""
        val accountId = call.getString("accountId") ?: ""
        val password = call.getString("password") ?: ""
        loginWorkspaceInternal(origin, accountId, password) { payload ->
            call.resolve(payload)
        }
    }

    internal fun loginWorkspaceInternal(
        origin: String,
        accountId: String,
        password: String,
        onComplete: (JSObject) -> Unit
    ) {
        networkExecutor.execute {
            val (result, sid) = BizHubAndroidAuthenticator.authenticateBlocking(origin, accountId, password)
            if (result.optBoolean("ok", false) && !sid.isNullOrEmpty()) {
                val cleanOrigin = result.optString("origin", "")
                BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN, cleanOrigin)
                BizHubKeystoreVault.writeString(context, BizHubKeystoreVault.KEY_SESSION_SID, sid)
                mainHandler.post {
                    BizHubAndroidAuthenticator.seedSessionCookieSync(cleanOrigin, sid)
                    hostActivity?.refreshAllowedBridgeBindings()
                    val targetUrl = BizHubAndroidOriginPolicy.mobileWorkspaceUrl(cleanOrigin)
                    if (targetUrl != null) {
                        bridge?.webView?.loadUrl(targetUrl)
                    }
                    onComplete(result)
                }
            } else {
                mainHandler.post { onComplete(result) }
            }
        }
    }

    @PluginMethod
    fun reconnectWorkspace(call: PluginCall) {
        reconnectWorkspaceInternal { ok ->
            call.resolve(JSObject().put("ok", ok))
        }
    }

    internal fun reconnectWorkspaceInternal(onComplete: (Boolean) -> Unit) {
        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(context)
        val targetUrl = BizHubAndroidOriginPolicy.mobileWorkspaceUrl(boundOrigin)
        if (boundOrigin.isEmpty() || targetUrl == null) {
            onComplete(false)
            return
        }
        val sid = BizHubKeystoreVault.readString(context, BizHubKeystoreVault.KEY_SESSION_SID).orEmpty()
        mainHandler.post {
            if (sid.isNotEmpty()) {
                BizHubAndroidAuthenticator.seedSessionCookieSync(boundOrigin, sid)
            }
            hostActivity?.refreshAllowedBridgeBindings()
            bridge?.webView?.loadUrl(targetUrl)
            onComplete(true)
        }
    }

    @PluginMethod
    fun haptic(call: PluginCall) {
        val style = (call.getString("style") ?: "light").lowercase()
        triggerHaptic(style)
        call.resolve()
    }

    @PluginMethod
    fun switchWorkspace(call: PluginCall) {
        performWorkspaceSwitchInternal {
            call.resolve()
        }
    }

    internal fun performWorkspaceSwitchInternal(onComplete: () -> Unit) {
        releaseAudioInternalSync()
        val oldOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(context)
        val oldSid = BizHubKeystoreVault.readString(context, BizHubKeystoreVault.KEY_SESSION_SID)
        BizHubKeystoreVault.clearWorkspaceCredentials(context)
        if (oldOrigin.isNotEmpty()) {
            BizHubAndroidAuthenticator.sendBestEffortLogoutAsync(oldOrigin, oldSid)
        }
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

    @PluginMethod
    fun voiceStart(call: PluginCall) {
        triggerHaptic("light")
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            requestPermissionForAlias("microphone", call, "onStartPermissionResult")
            return
        }
        startStreamingOnSerialExecutor { errorCode ->
            if (errorCode != null) {
                call.reject(errorCode, errorCode)
            } else {
                call.resolve()
            }
        }
    }

    @PermissionCallback
    private fun onStartPermissionResult(call: PluginCall) {
        if (getPermissionState("microphone") != PermissionState.GRANTED) {
            call.reject("Microphone permission denied", "voice_permission_denied")
            return
        }
        startStreamingOnSerialExecutor { errorCode ->
            if (errorCode != null) {
                call.reject(errorCode, errorCode)
            } else {
                call.resolve()
            }
        }
    }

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

    @PluginMethod
    fun voiceStop(call: PluginCall) {
        voiceStopInternal {
            call.resolve()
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

    @PluginMethod
    fun voiceRelease(call: PluginCall) {
        releaseAudioInternalSync()
        call.resolve()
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
        val payload = JSObject()
            .put("pcmBase64", b64)
            .put("rms", rms)
            .put("byteLength", chunk.size)
        notifyListeners("voicePcmChunk", payload)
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
