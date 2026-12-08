package cl.planos.local

import android.Manifest
import android.app.NotificationManager
import android.content.Intent
import android.content.res.Configuration
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.webkit.*
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.webkit.*
import org.json.JSONObject
import java.io.*
import java.util.concurrent.Executors

class MainActivity: ComponentActivity() {
    private lateinit var web: WebView
    private val executor = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private var exportFile: File? = null
    private val origin = "https://appassets.androidplatform.net"
    private var notificationReply: ((JSONObject) -> Unit)? = null
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        InboxWorker.schedule(applicationContext)
        notificationReply?.invoke(notificationState())
        notificationReply = null
    }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (!::web.isInitialized) {
                    dispatchDefaultBack()
                    return
                }
                web.evaluateJavascript("window.planosBack ? window.planosBack() : false") { handled ->
                    if (handled != "true" && !isDestroyed) {
                        if (web.canGoBack()) web.goBack() else dispatchDefaultBack()
                    }
                }
            }

            private fun dispatchDefaultBack() {
                isEnabled = false
                try {
                    onBackPressedDispatcher.onBackPressed()
                } finally {
                    isEnabled = true
                }
            }
        })
        setContentView(R.layout.planimetry_loading)
        executor.execute {
            try {
                LocalEngine.initialize(applicationContext)
                main.post { openWebView(state) }
            } catch (_: Exception) {
                main.post { setContentView(TextView(this).apply { text = "No se pudo preparar el almacenamiento local. Reinicia la app. Tus documentos se conservan."; setPadding(32,64,32,32) }) }
            }
        }
    }

    private fun openWebView(state: Bundle?) {
        web = WebView(this)
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = true
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            setSupportMultipleWindows(false)
            builtInZoomControls = false
            textZoom = 100
        }
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false)
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            setContentView(TextView(this).apply { text = "Actualiza Android System WebView para abrir esta aplicación." })
            return
        }
        WebViewCompat.addWebMessageListener(web, "PlanosNative", setOf(origin)) { _, message, source, isMainFrame, reply ->
            if (!isMainFrame || source.toString().trimEnd('/') != origin) return@addWebMessageListener
            val value = try { JSONObject(message.data ?: "") } catch (_: Exception) { return@addWebMessageListener }
            if (message.data!!.length > 2 * 1024 * 1024) return@addWebMessageListener
            val id = value.optString("id")
            if (value.optString("type") == "notifications") {
                val result = JSONObject().put("id", id)
                try {
                    updateNotifications(value.optString("action")) { state ->
                        reply.postMessage(result.put("result", state).toString())
                    }
                } catch (_: Exception) {
                    reply.postMessage(result.put("error", "No se pudo cambiar el permiso de notificaciones.").toString())
                }
                return@addWebMessageListener
            }
            executor.execute {
                val result = JSONObject().put("id", id)
                try {
                    when (value.getString("type")) {
                        "request" -> result.put("result", LocalEngine.response(applicationContext, value.getJSONObject("request").toString()))
                        "upload" -> result.put("result", LocalEngine.call(applicationContext, "upload_chunk", value.getString("file"), value.getString("data"), value.optBoolean("last"),value.optString("expectedUser")))
                        "sync" -> result.put("result", JSONObject(LocalEngine.call(applicationContext, "sync")))
                        "export" -> {
                            val response = LocalEngine.response(applicationContext, JSONObject().put("url", value.getString("url")).put("method","GET").toString())
                            val path = response.optString("file")
                            if (path.isBlank()) throw IOException("File unavailable")
                            val file = File(path).canonicalFile
                            if (!file.toPath().startsWith(filesDir.canonicalFile.toPath())) throw SecurityException()
                            main.post { chooseExport(file, value.optString("name","documento"), value.optString("mime","application/octet-stream")) }
                            result.put("result", true)
                        }
                        else -> throw SecurityException()
                    }
                    if (value.optString("type") == "request" && value.getJSONObject("request").optString("method") == "POST") {
                        SyncWorker.schedule(applicationContext)
                        val url = Uri.parse(value.getJSONObject("request").optString("url"))
                        if (result.optJSONObject("result")?.optInt("status") == 200 &&
                            url.path in listOf("/api/auth/login/", "/api/auth/logout/", "/mi-cuenta/contrasena/")) {
                            InboxWorker.clear(applicationContext)
                            InboxWorker.schedule(applicationContext)
                        }
                    }
                } catch (_: Exception) { result.put("error", "No se pudo completar la operación. Los cambios locales se conservan.") }
                main.post { reply.postMessage(result.toString()) }
            }
        }
        web.webViewClient = object: WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (request.url.scheme == "https" && request.url.host == "appassets.androidplatform.net") return false
                if (request.url.scheme in listOf("https", "http")) startActivity(Intent(Intent.ACTION_VIEW,request.url))
                return true
            }
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                if (request.url.scheme != "https" || request.url.host != "appassets.androidplatform.net") return blocked()
                return try {
                    val path = request.url.path ?: "/"
                    if (path.startsWith("/static/") || path.startsWith("/native/")) {
                        val asset = path.removePrefix("/")
                        if (asset.contains("..")) return blocked()
                        val mime = when {
                            path.endsWith(".mjs") || path.endsWith(".js") -> "application/javascript"
                            path.endsWith(".wasm") -> "application/wasm"
                            path.endsWith(".css") -> "text/css"
                            else -> MimeTypeMap.getSingleton().getMimeTypeFromExtension(path.substringAfterLast('.')) ?: "application/octet-stream"
                        }
                        WebResourceResponse(mime, "UTF-8", assets.open(asset))
                    } else {
                        val response = JSONObject(LocalEngine.call(applicationContext, "resource", request.url.toString()))
                        val headers = response.getJSONObject("headers")
                        val outputHeaders = mutableMapOf<String,String>()
                        headers.keys().forEach { key -> if (!key.equals("set-cookie",true)) outputHeaders[key]=headers.getString(key) }
                        outputHeaders["Content-Security-Policy"] = "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; worker-src 'self' blob:; connect-src 'self'; frame-src 'none'; object-src 'none'"
                        val type = headers.optString("Content-Type","application/octet-stream").substringBefore(';')
                        var status = response.getInt("status")
                        var body: InputStream
                        if (response.has("file")) {
                            val file = File(response.getString("file")).canonicalFile
                            if (!file.toPath().startsWith(filesDir.canonicalFile.toPath())) return blocked()
                            body = FileInputStream(file)
                            val range = request.requestHeaders.entries.firstOrNull { it.key.equals("Range",true) }?.value
                            val match = range?.let { Regex("bytes=(\\d+)-(\\d*)").matchEntire(it) }
                            if (match != null) {
                                val start = match.groupValues[1].toLong()
                                val end = match.groupValues[2].toLongOrNull()?.coerceAtMost(file.length()-1) ?: (file.length()-1)
                                if (start > end || start >= file.length()) { body.close(); return WebResourceResponse(type,null,416,"Range Not Satisfiable",mapOf("Content-Range" to "bytes */${file.length()}"),ByteArrayInputStream(byteArrayOf())) }
                                body.skip(start)
                                val count = end-start+1
                                body = LimitedStream(body,count)
                                status = 206
                                outputHeaders["Content-Range"]="bytes $start-$end/${file.length()}"
                                outputHeaders["Content-Length"]=count.toString()
                            } else outputHeaders["Content-Length"]=file.length().toString()
                            outputHeaders["Accept-Ranges"]="bytes"
                        } else body = ByteArrayInputStream(response.optString("text").toByteArray(Charsets.UTF_8))
                        if (status in 300..399) { body.close(); blocked() }
                        else WebResourceResponse(type, "UTF-8", status, if(status<400) "OK" else "Error", outputHeaders, body)
                    }
                } catch (_: Exception) { blocked() }
            }
        }
        web.webChromeClient = object: WebChromeClient() {
            override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = callback
                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
                startActivityForResult(intent, 31)
                return true
            }
        }
        setContentView(web)
        web.loadUrl(if (intent.action == InboxWorker.OPEN_INBOX) "$origin/notificaciones/" else "$origin/")
        SyncWorker.schedule(applicationContext)
        InboxWorker.schedule(applicationContext)
    }
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (::web.isInitialized && intent.action == InboxWorker.OPEN_INBOX) web.loadUrl("$origin/notificaciones/")
    }
    override fun onResume() {
        super.onResume()
        if (::web.isInitialized) {
            InboxWorker.schedule(applicationContext)
            web.evaluateJavascript("window.dispatchEvent(new Event('planos-notifications-resume'))", null)
        }
    }

    private fun canRequestNotificationPermission(): Boolean = InboxWorker.needsPermission(this) &&
        (!InboxWorker.preferences(this).getBoolean("permissionRequested", false) ||
            shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS))

    private fun notificationState(): JSONObject = JSONObject()
        .put("active", InboxWorker.isActive(this))
        .put("blocked", !InboxWorker.isAllowed(this) && !canRequestNotificationPermission())

    private fun updateNotifications(action: String, reply: (JSONObject) -> Unit) {
        when (action) {
            "state" -> Unit
            "disable" -> InboxWorker.setEnabled(applicationContext, false)
            "enable" -> {
                InboxWorker.setEnabled(applicationContext, true)
                if (canRequestNotificationPermission()) {
                    check(notificationReply == null)
                    notificationReply = reply
                    try {
                        notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
                        InboxWorker.preferences(this).edit().putBoolean("permissionRequested", true).apply()
                    } catch (error: Exception) {
                        notificationReply = null
                        throw error
                    }
                    return
                }
                if (!InboxWorker.isAllowed(this)) openNotificationSettings()
            }
            else -> throw IllegalArgumentException("Acción de notificaciones no válida.")
        }
        reply(notificationState())
    }

    private fun openNotificationSettings() {
        val manager = getSystemService(NotificationManager::class.java)
        val intent = if (manager.areNotificationsEnabled() &&
            manager.getNotificationChannel(InboxWorker.CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE) {
            Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_CHANNEL_ID, InboxWorker.CHANNEL)
        } else {
            Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
        }
        startActivity(intent.putExtra(Settings.EXTRA_APP_PACKAGE, packageName))
    }
    private fun blocked() = WebResourceResponse("text/plain","UTF-8",404,"Not Found",emptyMap(),ByteArrayInputStream("Recurso no disponible".toByteArray()))
    private fun chooseExport(file: File, name: String, mime: String) {
        exportFile = file
        startActivityForResult(Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType(mime).putExtra(Intent.EXTRA_TITLE,File(name).name),32)
    }
    override fun onActivityResult(request: Int, result: Int, data: Intent?) {
        super.onActivityResult(request,result,data)
        if (request==31) {
            val values = if(result==RESULT_OK) data?.clipData?.let { clip -> Array(clip.itemCount) { clip.getItemAt(it).uri } } ?: data?.data?.let { arrayOf(it) } else null
            fileCallback?.onReceiveValue(values); fileCallback=null
        }
        if(request==32 && result==RESULT_OK) {
            val uri=data?.data; val source=exportFile; exportFile=null
            if(uri!=null && source!=null) executor.execute { contentResolver.openOutputStream(uri)?.use { out -> source.inputStream().use { it.copyTo(out) } } }
        }
    }
    override fun onConfigurationChanged(config: Configuration) { super.onConfigurationChanged(config) }
    override fun onDestroy() { fileCallback?.onReceiveValue(null); if(::web.isInitialized) web.destroy(); super.onDestroy() }
}

private class LimitedStream(input: InputStream, private var remaining: Long): FilterInputStream(input) {
    override fun read(): Int { if(remaining<=0) return -1; val value=super.read(); if(value>=0) remaining--; return value }
    override fun read(bytes: ByteArray, offset: Int, length: Int): Int { if(remaining<=0) return -1; val n=super.read(bytes,offset,minOf(length.toLong(),remaining).toInt()); if(n>0) remaining-=n; return n }
}
