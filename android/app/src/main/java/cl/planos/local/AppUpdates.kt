package cl.planos.local

import android.content.Context
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.os.Build
import android.os.SystemClock
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.net.URL
import java.security.MessageDigest
import javax.net.ssl.HttpsURLConnection

internal object AppUpdates {
    private const val repository = "XDedero/APK_planos"
    private const val checkInterval = 5 * 60 * 1000L
    private const val directory = "app-updates"
    private val versionPattern = Regex("""v?(\d+)\.(\d+)\.(\d+)""")
    private val sha256Pattern = Regex("sha256:[a-f0-9]{64}")
    private val downloadHosts = setOf("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
    private var checkedAt: Long? = null
    private var cached: Release? = null

    data class Release(val version: String, val url: String, val bytes: Long, val digest: String?)

    @Synchronized
    fun latest(force: Boolean = false): Release? {
        if (!force && checkedAt?.let { SystemClock.elapsedRealtime() - it < checkInterval } == true) return cached
        val url = URL("https://api.github.com/repos/$repository/releases/latest")
        val connection = connect(url, timeout = 6_000)
        connection.setRequestProperty("Accept", "application/vnd.github+json")
        try {
            cached = when (connection.responseCode) {
                404 -> null
                200 -> connection.inputStream.bufferedReader(Charsets.UTF_8).use {
                    releaseFor(JSONObject(it.readText()), BuildConfig.VERSION_NAME)
                }
                else -> throw IOException("GitHub Releases no respondió correctamente.")
            }
            checkedAt = SystemClock.elapsedRealtime()
            return cached
        } finally {
            connection.disconnect()
        }
    }

    internal fun releaseFor(release: JSONObject, installed: String): Release? {
        val tag = release.optString("tag_name")
        val version = version(tag) ?: return null
        val current = version(installed.removeSuffix("-debug")) ?: return null
        val changed = version.indices.firstOrNull { version[it] != current[it] } ?: return null
        if (version[changed] < current[changed] || release.optBoolean("draft") || release.optBoolean("prerelease")) {
            return null
        }
        val label = tag.removePrefix("v")
        val assetName = "PlanosLocal-${label}-arm64.apk"
        val expectedUrl = "https://github.com/$repository/releases/download/$tag/$assetName"
        val assets = release.optJSONArray("assets") ?: return null
        for (index in 0 until assets.length()) {
            val asset = assets.optJSONObject(index) ?: continue
            val bytes = asset.optLong("size")
            if (asset.optString("name") != assetName || asset.optString("browser_download_url") != expectedUrl || bytes <= 0) {
                continue
            }
            val digest = asset.optString("digest", "").takeIf(sha256Pattern::matches)?.removePrefix("sha256:")
            return Release(label, expectedUrl, bytes, digest)
        }
        return null
    }

    fun preparedApk(context: Context) = File(context.cacheDir, "$directory/PlanosLocal.apk")

    fun download(context: Context, release: Release) {
        val destination = preparedApk(context)
        val folder = destination.parentFile ?: throw IOException("No se encontró la carpeta de descargas.")
        if (!folder.isDirectory && !folder.mkdirs()) throw IOException("No se pudo preparar la descarga.")
        if (destination.length() == release.bytes && runCatching {
            verify(context, destination, release.version)
            release.digest == null || destination.inputStream().use { digest ->
                val hash = MessageDigest.getInstance("SHA-256")
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val count = digest.read(buffer)
                    if (count < 0) break
                    hash.update(buffer, 0, count)
                }
                hex(hash.digest()) == release.digest
            }
        }.getOrDefault(false)) return

        val partial = File.createTempFile("update-", ".apk", folder)
        try {
            transfer(release, partial)
            verify(context, partial, release.version)
            if (!partial.renameTo(destination)) throw IOException("No se pudo guardar la actualización.")
        } finally {
            partial.delete()
        }
    }

    private fun transfer(release: Release, file: File) {
        var url = URL(release.url)
        repeat(5) {
            if (url.protocol != "https" || url.host !in downloadHosts || url.userInfo != null ||
                url.port !in listOf(-1, 443)) throw IOException("GitHub devolvió una dirección de descarga no válida.")
            val connection = connect(url, timeout = 20_000)
            try {
                when (connection.responseCode) {
                    200 -> {
                        val hash = MessageDigest.getInstance("SHA-256")
                        connection.inputStream.use { input ->
                            file.outputStream().buffered().use { output ->
                                val buffer = ByteArray(64 * 1024)
                                var remaining = release.bytes
                                while (true) {
                                    val count = input.read(buffer)
                                    if (count < 0) break
                                    remaining -= count
                                    if (remaining < 0) throw IOException("El tamaño del APK no coincide con GitHub.")
                                    output.write(buffer, 0, count)
                                    hash.update(buffer, 0, count)
                                }
                                if (remaining != 0L) throw IOException("La descarga del APK quedó incompleta.")
                            }
                        }
                        if (release.digest != null && hex(hash.digest()) != release.digest) {
                            throw IOException("El APK descargado no coincide con la versión publicada.")
                        }
                        return
                    }
                    301, 302, 303, 307, 308 -> {
                        val location = connection.getHeaderField("Location")
                            ?: throw IOException("Falta la dirección de descarga.")
                        url = URL(url, location)
                    }
                    else -> throw IOException("GitHub no pudo entregar el APK.")
                }
            } finally {
                connection.disconnect()
            }
        }
        throw IOException("No se pudo completar la descarga del APK.")
    }

    @Suppress("DEPRECATION")
    fun verify(context: Context, apk: File, expectedVersion: String? = null) {
        val flags = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES
        val manager = context.packageManager
        val installed = manager.getPackageInfo(context.packageName, flags)
        val candidate = manager.getPackageArchiveInfo(apk.absolutePath, flags)
            ?: throw IOException("Android no pudo leer el APK descargado.")
        if (candidate.packageName != installed.packageName || versionCode(candidate) <= versionCode(installed) ||
            expectedVersion != null && candidate.versionName != expectedVersion) {
            throw IOException("El archivo no corresponde a una versión más reciente de Planos Local.")
        }
        val original = signers(installed)
        if (original.isEmpty() || signers(candidate) != original) {
            throw IOException("Esta actualización usa otro certificado. Para conservar los datos se requiere una APK firmada con el certificado de la app instalada.")
        }
    }

    @Suppress("DEPRECATION")
    private fun signers(info: PackageInfo): Set<String> {
        val signatures = if (Build.VERSION.SDK_INT >= 28) info.signingInfo?.apkContentsSigners else info.signatures
        return signatures.orEmpty().map { hex(it.toByteArray()) }.toSet()
    }

    @Suppress("DEPRECATION")
    private fun versionCode(info: PackageInfo): Long =
        if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else info.versionCode.toLong()

    private fun hex(bytes: ByteArray) = bytes.toHexString()

    private fun connect(url: URL, timeout: Int) =
        (url.openConnection() as HttpsURLConnection).apply {
            connectTimeout = timeout
            readTimeout = timeout
            instanceFollowRedirects = false
            setRequestProperty("User-Agent", "PlanosLocal-Android")
        }

    private fun version(value: String): List<Int>? =
        versionPattern.matchEntire(value)?.groupValues?.drop(1)?.mapNotNull(String::toIntOrNull)?.takeIf { it.size == 3 }
}
