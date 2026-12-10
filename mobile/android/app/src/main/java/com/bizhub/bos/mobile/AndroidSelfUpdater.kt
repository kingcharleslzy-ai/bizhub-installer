package com.bizhub.bos.mobile

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.widget.ProgressBar
import androidx.core.content.FileProvider
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/**
 * 安卓内测包自带检查更新（不上 Google Play，所以不能用 Play 的应用内更新）。
 *
 * 口径照搬桌面版内测更新通道：本仓公开 GitHub Release，标签以 android-v 开头，
 * Release 附带的 android-update.json 是版本号、安装包文件名、字节数、SHA-256 的唯一依据。
 * 清单和安装包都从 api.github.com 的附件地址下（国内平板连 github.com 网页常超时，
 * 附件地址会转到 release-assets 下载域，实测可用）。
 * 下载完核字节数和 SHA-256，再交给系统安装界面；系统自己还会核新包签名必须和已装的一致。
 */
class AndroidSelfUpdater(private val activity: Activity) {

    companion object {
        private const val RELEASES_API =
            "https://api.github.com/repos/kingcharleslzy-ai/bizhub-installer/releases?per_page=20"
        private const val TAG_PREFIX = "android-v"
        private const val MANIFEST_NAME = "android-update.json"
        private const val MANIFEST_SCHEMA = "bizhub.android-update.v1"
        private const val ALLOWED_API_PREFIX = "https://api.github.com/repos/kingcharleslzy-ai/bizhub-installer/releases/assets/"
        private const val MAX_APK_BYTES = 200L * 1024 * 1024
        private const val CHECK_INTERVAL_MS = 6L * 60 * 60 * 1000
        private const val PREFS = "bizhub_self_update"
        private const val KEY_LAST_CHECK = "last_check_ms"
    }

    private data class Candidate(
        val versionCode: Long,
        val versionName: String,
        val notes: String,
        val apkName: String,
        val apkUrl: String,
        val bytes: Long,
        val sha256: String,
    )

    @Volatile private var busy = false
    private var pendingApk: File? = null

    /** 打开 App、回到前台时调用；6 小时内只查一次，查不到或网络不通都静默跳过。 */
    fun checkInBackground(force: Boolean = false) {
        if (busy) return
        val prefs = activity.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        if (!force && now - prefs.getLong(KEY_LAST_CHECK, 0L) < CHECK_INTERVAL_MS) return
        busy = true
        Thread {
            try {
                val candidate = findNewerRelease()
                prefs.edit().putLong(KEY_LAST_CHECK, now).apply()
                if (candidate != null) activity.runOnUiThread { offer(candidate) }
            } catch (_: Exception) {
                // 网络不通、清单不对都不打扰使用，下次打开再查
            } finally {
                busy = false
            }
        }.start()
    }

    /** 去系统设置里允许“安装未知应用”后回到 App，接着装刚才下好的包。 */
    fun resumePendingInstall() {
        val apk = pendingApk ?: return
        if (canInstall()) {
            pendingApk = null
            launchInstaller(apk)
        }
    }

    private fun installedVersionCode(): Long {
        val info = activity.packageManager.getPackageInfo(activity.packageName, 0)
        return if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else @Suppress("DEPRECATION") info.versionCode.toLong()
    }

    private fun findNewerRelease(): Candidate? {
        val releases = JSONArray(String(httpGet(RELEASES_API, "application/vnd.github+json", 2L * 1024 * 1024), Charsets.UTF_8))
        for (i in 0 until releases.length()) {
            val release = releases.getJSONObject(i)
            if (release.optBoolean("draft") || !release.optString("tag_name").startsWith(TAG_PREFIX)) continue
            val assets = release.optJSONArray("assets") ?: continue
            val byName = HashMap<String, String>()
            for (j in 0 until assets.length()) {
                val asset = assets.getJSONObject(j)
                byName[asset.optString("name")] = asset.optString("url")
            }
            val manifestUrl = byName[MANIFEST_NAME] ?: continue
            // 最新的一个带清单的 android-v 版本说了算，不往回翻旧版本
            val manifest = JSONObject(String(httpGet(requireAllowed(manifestUrl), "application/octet-stream", 64L * 1024), Charsets.UTF_8))
            if (manifest.optString("schema_version") != MANIFEST_SCHEMA) return null
            val versionCode = manifest.optLong("version_code", -1)
            if (versionCode <= installedVersionCode()) return null
            val apk = manifest.getJSONObject("apk")
            val apkName = apk.optString("name")
            val bytes = apk.optLong("bytes", -1)
            val sha = apk.optString("sha256").lowercase()
            val apkUrl = byName[apkName]
            if (!apkName.endsWith(".apk") || apkUrl == null || bytes <= 0 || bytes > MAX_APK_BYTES ||
                !Regex("^[0-9a-f]{64}$").matches(sha)
            ) return null
            return Candidate(
                versionCode = versionCode,
                versionName = manifest.optString("version_name").take(40),
                notes = manifest.optString("release_notes").take(400),
                apkName = apkName,
                apkUrl = requireAllowed(apkUrl),
                bytes = bytes,
                sha256 = sha,
            )
        }
        return null
    }

    private fun offer(candidate: Candidate) {
        if (activity.isFinishing || activity.isDestroyed) return
        val message = buildString {
            append("新版本 ").append(candidate.versionName).append(" 已发布，更新后重新打开即可。")
            if (candidate.notes.isNotBlank()) append("\n\n").append(candidate.notes)
        }
        AlertDialog.Builder(activity)
            .setTitle("有新版本")
            .setMessage(message)
            .setPositiveButton("更新") { _, _ -> download(candidate) }
            .setNegativeButton("以后再说", null)
            .show()
    }

    private fun download(candidate: Candidate) {
        val bar = ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            setPadding(48, 24, 48, 0)
        }
        val dialog = AlertDialog.Builder(activity)
            .setTitle("正在下载新版本")
            .setView(bar)
            .setCancelable(false)
            .show()
        busy = true
        Thread {
            val result = runCatching { fetchApk(candidate) { pct -> activity.runOnUiThread { bar.progress = pct } } }
            busy = false
            activity.runOnUiThread {
                dialog.dismiss()
                result.onSuccess { install(it) }.onFailure {
                    AlertDialog.Builder(activity)
                        .setTitle("下载没成功")
                        .setMessage("网络不稳或文件不完整，稍后再打开 App 会再提示。")
                        .setPositiveButton("好", null)
                        .show()
                }
            }
        }.start()
    }

    private fun fetchApk(candidate: Candidate, onProgress: (Int) -> Unit): File {
        val dir = File(activity.cacheDir, "updates").apply { mkdirs() }
        dir.listFiles()?.forEach { it.delete() }
        val target = File(dir, "bizhub-bos-${candidate.versionCode}.apk")
        val digest = MessageDigest.getInstance("SHA-256")
        var total = 0L
        val conn = open(candidate.apkUrl, "application/octet-stream")
        try {
            conn.inputStream.use { input ->
                target.outputStream().use { out ->
                    val buf = ByteArray(64 * 1024)
                    var lastPct = -1
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        total += n
                        if (total > candidate.bytes) throw IllegalStateException("too_large")
                        digest.update(buf, 0, n)
                        out.write(buf, 0, n)
                        val pct = (total * 100 / candidate.bytes).toInt()
                        if (pct != lastPct) { lastPct = pct; onProgress(pct) }
                    }
                }
            }
        } finally {
            conn.disconnect()
        }
        val sha = digest.digest().joinToString("") { "%02x".format(it) }
        if (total != candidate.bytes || sha != candidate.sha256) {
            target.delete()
            throw IllegalStateException("checksum_mismatch")
        }
        return target
    }

    private fun canInstall(): Boolean =
        Build.VERSION.SDK_INT < 26 || activity.packageManager.canRequestPackageInstalls()

    private fun install(apk: File) {
        if (canInstall()) {
            launchInstaller(apk)
            return
        }
        // 第一次更新要在系统设置里允许本 App 安装应用，允许后返回会接着装
        pendingApk = apk
        AlertDialog.Builder(activity)
            .setTitle("允许安装更新")
            .setMessage("第一次更新需要在接下来的设置页打开“允许来自此来源的应用”，然后返回。")
            .setPositiveButton("去设置") { _, _ ->
                activity.startActivity(
                    Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${activity.packageName}"))
                )
            }
            .setNegativeButton("以后再说") { _, _ -> pendingApk = null }
            .show()
    }

    private fun launchInstaller(apk: File) {
        val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.fileprovider", apk)
        val intent = Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        activity.startActivity(intent)
    }

    private fun requireAllowed(url: String): String {
        if (!url.startsWith(ALLOWED_API_PREFIX)) throw IllegalStateException("asset_url_not_allowed")
        return url
    }

    private fun open(url: String, accept: String): HttpURLConnection {
        val conn = URL(url).openConnection() as HttpURLConnection
        conn.connectTimeout = 15_000
        conn.readTimeout = 30_000
        conn.instanceFollowRedirects = true
        conn.setRequestProperty("Accept", accept)
        conn.setRequestProperty("User-Agent", "BizHub-BOS-Android")
        if (conn.responseCode !in 200..299) {
            conn.disconnect()
            throw IllegalStateException("http_${conn.responseCode}")
        }
        val finalHost = conn.url.host
        if (finalHost != "api.github.com" && !finalHost.endsWith(".githubusercontent.com")) {
            conn.disconnect()
            throw IllegalStateException("host_not_allowed")
        }
        return conn
    }

    private fun httpGet(url: String, accept: String, limit: Long): ByteArray {
        val conn = open(url, accept)
        try {
            conn.inputStream.use { input ->
                val out = ByteArrayOutputStream()
                val buf = ByteArray(16 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    if (out.size() + n > limit) throw IllegalStateException("too_large")
                    out.write(buf, 0, n)
                }
                return out.toByteArray()
            }
        } finally {
            conn.disconnect()
        }
    }
}
