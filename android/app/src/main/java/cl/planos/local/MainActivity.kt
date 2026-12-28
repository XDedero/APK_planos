package cl.planos.local

import android.Manifest
import android.app.NotificationManager
import android.content.Intent
import android.content.res.Configuration
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.OpenableColumns
import android.provider.Settings
import android.webkit.*
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.FileProvider
import androidx.webkit.*
import org.json.JSONArray
import org.json.JSONObject
import java.io.*
import java.util.UUID
import java.util.concurrent.Executors

class MainActivity: ComponentActivity() {
    private lateinit var web: WebView
    private val executor = Executors.newFixedThreadPool(4)
    private val updatesExecutor = Executors.newSingleThreadExecutor()
    private val pickerExecutor = Executors.newSingleThreadExecutor()
    private val inboxPollExecutor = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var foregroundActive = false
    private val foregroundInboxPollMs = 15_000L
    private val foregroundInboxPollRunnable: Runnable = object : Runnable {
        override fun run() {
            if (!foregroundActive || isDestroyed || inboxPollExecutor.isShutdown) return
            val self = this
            runCatching {
                inboxPollExecutor.execute {
                    try {
                        if (foregroundActive && !isDestroyed && InboxWorker.isActive(applicationContext)) {
                            runCatching { InboxWorker.pollNow(applicationContext) }
                        }
                    } finally {
                        main.post {
                            if (foregroundActive && !isDestroyed) {
                                main.removeCallbacks(self)
                                main.postDelayed(self, foregroundInboxPollMs)
                            }
                        }
                    }
                }
            }
        }
    }

    private fun startForegroundInboxPolling() {
        main.removeCallbacks(foregroundInboxPollRunnable)
        main.postDelayed(foregroundInboxPollRunnable, foregroundInboxPollMs)
    }

    private fun stopForegroundInboxPolling() {
        main.removeCallbacks(foregroundInboxPollRunnable)
    }
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private var exportFile: File? = null
    private val origin = "https://appassets.androidplatform.net"
    @Volatile private var waitingForFilePicker = false
    @Volatile private var awaitingPickerResult = false
    @Volatile private var pickerRecreated = false
    @Volatile private var pendingPickedFile: JSONObject? = null
    @Volatile private var pickerReturnPath: String = ""
    @Volatile private var pendingPickerContext: String? = null
    private val pickedTokenRegex = Regex("^[0-9a-f]{32}$")

    private fun safeReturnPath(rawUrl: String?): String {
        if (rawUrl.isNullOrBlank()) return ""
        return runCatching {
            val uri = Uri.parse(rawUrl)
            val validOrigin = uri.scheme == null || (uri.scheme == "https" && uri.host == "appassets.androidplatform.net")
            if (!validOrigin) return@runCatching ""
            val path = uri.path ?: ""
            if (path == "/notificaciones" || path == "/notificaciones/") "/notificaciones/" else ""
        }.getOrDefault("")
    }

    private fun serializeStagedFile(info: JSONObject): JSONObject? {
        val token = info.optString("token")
        val staged = if (pickedTokenRegex.matches(token)) File(pendingPickerDir(), "$token.bin") else null
        if (staged == null || !staged.isFile) return null
        return JSONObject()
            .put("token", token)
            .put("name", info.optString("name", "archivo"))
            .put("mime", info.optString("mime", "application/octet-stream"))
            .put("size", info.optLong("size", staged.length()))
            .put("url", "/__picked_file/$token")
    }

    private fun pendingPickerDir(): File {
        val dir = File(filesDir, "pending-picker")
        if (dir.isFile) dir.delete()
        if (!dir.exists()) dir.mkdirs()
        return dir
    }
    private var notificationReply: ((JSONObject) -> Unit)? = null
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        InboxWorker.schedule(applicationContext)
        notificationReply?.invoke(notificationState())
        notificationReply = null
    }
    private var downloadInProgress = false
    private var waitingForInstallPermission = false
    private val installPermission = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        if (!waitingForInstallPermission) return@registerForActivityResult
        waitingForInstallPermission = false
        if (!packageManager.canRequestPackageInstalls()) {
            updateMessage("Activa «Permitir desde esta fuente» para instalar la actualización.")
            return@registerForActivityResult
        }
        updatesExecutor.execute {
            runCatching { AppUpdates.verify(this, AppUpdates.preparedApk(this)) }
                .onSuccess {
                    main.post {
                        if (!isDestroyed) runCatching { openSystemInstaller() }
                            .onFailure { updateMessage("Android no pudo abrir el instalador.") }
                    }
                }
                .onFailure { main.post { updateMessage("Vuelve a pulsar Actualizar para preparar el APK.") } }
        }
    }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        waitingForInstallPermission = state?.getBoolean("awaiting-apk-install") ?: false
        waitingForFilePicker = state?.getBoolean("awaiting-file-picker") ?: false
        awaitingPickerResult = state?.getBoolean("awaiting-file-picker") ?: false
        pickerRecreated = state != null && waitingForFilePicker
        pendingPickedFile = state?.getString("pending-picked-file")?.let { raw -> runCatching { JSONObject(raw) }.getOrNull() }
        pickerReturnPath = if (pickerRecreated || pendingPickedFile != null) {
            safeReturnPath(state?.getString("picker-return-path"))
        } else ""
        pendingPickerContext = if (pickerRecreated || pendingPickedFile != null) {
            state?.getString("picker-context")
        } else null
        pickerExecutor.execute {
            runCatching {
                val dir = pendingPickerDir()
                val cutoff = System.currentTimeMillis() - 60 * 60 * 1000L
                dir.listFiles()?.forEach { f ->
                    if (f.isFile && f.lastModified() < cutoff) f.delete()
                }
            }
        }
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
            if (value.optString("type") == "app-version") {
                val result = JSONObject().put("id", id)
                    .put("result", JSONObject().put("version", BuildConfig.VERSION_NAME))
                main.post { if (!isDestroyed) reply.postMessage(result.toString()) }
                return@addWebMessageListener
            }
            if (value.optString("type") == "check-update") {
                updatesExecutor.execute {
                    val result = JSONObject().put("id", id)
                    try {
                        val release = AppUpdates.latest(value.optBoolean("force"))
                        result.put("result", JSONObject()
                            .put("version", release?.version ?: BuildConfig.VERSION_NAME)
                            .put("currentVersion", BuildConfig.VERSION_NAME)
                            .put("available", release != null))
                    } catch (_: Exception) {
                        result.put("error", "No se pudo buscar una actualización. Comprueba tu conexión y vuelve a intentar.")
                    }
                    main.post { if (!isDestroyed) reply.postMessage(result.toString()) }
                }
                return@addWebMessageListener
            }
            if (value.optString("type") == "install-update") {
                requestApkUpdate(id, reply)
                return@addWebMessageListener
            }
            if (value.optString("type") == "set-picker-context") {
                val raw = value.optString("context", "")
                if (raw.length <= 32 * 1024) {
                    pendingPickerContext = raw.ifEmpty { null }
                }
                val result = JSONObject().put("id", id).put("result", true)
                main.post { if (!isDestroyed) reply.postMessage(result.toString()) }
                return@addWebMessageListener
            }
            if (value.optString("type") == "consume-picked-file") {
                pickerExecutor.execute {
                    val result = JSONObject().put("id", id)
                    val info = pendingPickedFile
                    val stillWaiting = awaitingPickerResult && info == null
                    if (stillWaiting) {
                        val pendingPayload = JSONObject().put("pending", true).put("recreated", true)
                        pendingPickerContext?.let { pendingPayload.put("context", it) }
                        result.put("result", pendingPayload)
                        main.post { if (!isDestroyed) reply.postMessage(result.toString()) }
                        return@execute
                    }
                    val wasRecreated = pickerRecreated
                    val savedContext = pendingPickerContext
                    pendingPickedFile = null
                    pickerRecreated = false
                    pickerReturnPath = ""
                    pendingPickerContext = null
                    val payload = JSONObject().put("recreated", wasRecreated || info != null)
                        .put("cancelled", info?.optBoolean("cancelled", false) == true)
                    savedContext?.let { payload.put("context", it) }
                    if (info != null && !info.optBoolean("cancelled", false)) {
                        val validFiles = JSONArray()
                        val rawFiles = info.optJSONArray("files")
                        if (rawFiles != null && rawFiles.length() > 0) {
                            for (i in 0 until rawFiles.length()) {
                                rawFiles.optJSONObject(i)?.let { serializeStagedFile(it) }?.let { validFiles.put(it) }
                            }
                        } else {
                            serializeStagedFile(info)?.let { validFiles.put(it) }
                        }
                        if (validFiles.length() > 0) {
                            payload.put("file", validFiles.getJSONObject(0))
                            payload.put("files", validFiles)
                        }
                    }
                    result.put("result", payload)
                    main.post { if (!isDestroyed) reply.postMessage(result.toString()) }
                }
                return@addWebMessageListener
            }
            if (value.optString("type") == "clear-picked-file") {
                val token = value.optString("token")
                val tokens = value.optJSONArray("tokens")
                pickerExecutor.execute {
                    if (pickedTokenRegex.matches(token)) {
                        runCatching { File(pendingPickerDir(), "$token.bin").delete() }
                    }
                    if (tokens != null) {
                        for (i in 0 until tokens.length()) {
                            val item = tokens.optString(i)
                            if (pickedTokenRegex.matches(item)) {
                                runCatching { File(pendingPickerDir(), "$item.bin").delete() }
                            }
                        }
                    }
                    val result = JSONObject().put("id", id).put("result", true)
                    main.post { if (!isDestroyed) reply.postMessage(result.toString()) }
                }
                return@addWebMessageListener
            }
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
                    } else if (path.startsWith("/__picked_file/")) {
                        val token = path.removePrefix("/__picked_file/")
                        if (!pickedTokenRegex.matches(token)) return blocked()
                        val base = pendingPickerDir().canonicalFile
                        val file = File(base, "$token.bin").canonicalFile
                        if (!file.toPath().startsWith(base.toPath()) || !file.isFile) return blocked()
                        val headers = mutableMapOf(
                            "Content-Length" to file.length().toString(),
                            "Accept-Ranges" to "bytes",
                            "Cache-Control" to "no-store",
                            "X-Content-Type-Options" to "nosniff",
                        )
                        WebResourceResponse("application/octet-stream", null, 200, "OK", headers, FileInputStream(file))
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
                } catch (error: Exception) {
                    android.util.Log.e("PlanosLocal", "shouldInterceptRequest error: ${request.url.path}", error)
                    blocked()
                }
            }
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                if (::web.isInitialized && view == web) {
                    if (waitingForFilePicker || fileCallback != null) {
                        if (pickerReturnPath.isEmpty()) pickerReturnPath = safeReturnPath(view.url)
                        fileCallback = null
                        awaitingPickerResult = true
                        pickerRecreated = true
                    }
                    runCatching { web.destroy() }
                    main.post { if (!isDestroyed) openWebView(null) }
                    return true
                }
                return super.onRenderProcessGone(view, detail)
            }
        }
        web.webChromeClient = object: WebChromeClient() {
            override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = callback
                waitingForFilePicker = true
                awaitingPickerResult = true
                pickerRecreated = false
                pendingPickedFile = null
                pickerReturnPath = safeReturnPath(view.url)
                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
                try {
                    startActivityForResult(intent, 31)
                } catch (_: Exception) {
                    waitingForFilePicker = false
                    awaitingPickerResult = false
                    pickerReturnPath = ""
                    fileCallback?.onReceiveValue(null)
                    fileCallback = null
                    return false
                }
                return true
            }
        }
        setContentView(web)
        val resumeInbox = (pickerRecreated || awaitingPickerResult || pendingPickedFile != null) &&
            pickerReturnPath == "/notificaciones/"
        web.loadUrl(when {
            resumeInbox -> "$origin/notificaciones/"
            intent.action == InboxWorker.OPEN_INBOX -> "$origin/notificaciones/"
            intent.action == InboxWorker.OPEN_UPDATE -> "$origin/?actualizar=1"
            else -> "$origin/"
        })
        SyncWorker.schedule(applicationContext)
        InboxWorker.schedule(applicationContext)
        if (foregroundActive) startForegroundInboxPolling()
    }
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (!::web.isInitialized) return
        when (intent.action) {
            InboxWorker.OPEN_INBOX -> web.loadUrl("$origin/notificaciones/")
            InboxWorker.OPEN_UPDATE -> {
                if (Uri.parse(web.url.orEmpty()).path == "/") {
                    web.evaluateJavascript("if (window.relPWA) window.relPWA.checkUpdate()", null)
                } else web.loadUrl("$origin/?actualizar=1")
            }
        }
    }
    override fun onResume() {
        super.onResume()
        foregroundActive = true
        if (::web.isInitialized) {
            SyncWorker.schedule(applicationContext)
            InboxWorker.schedule(applicationContext)
            startForegroundInboxPolling()
            web.evaluateJavascript(
                "window.dispatchEvent(new Event('planos-notifications-resume'));" +
                    "window.dispatchEvent(new Event('planos-update-resume'));", null
            )
        }
    }

    override fun onPause() {
        foregroundActive = false
        stopForegroundInboxPolling()
        super.onPause()
    }

    private fun requestApkUpdate(id: String, reply: JavaScriptReplyProxy) {
        val response = JSONObject().put("id", id)
        if (downloadInProgress || waitingForInstallPermission) {
            reply.postMessage(response.put("error", "Ya hay una actualización en curso.").toString())
            return
        }
        downloadInProgress = true
        updatesExecutor.execute {
            val preparation = runCatching {
                val release = AppUpdates.latest() ?: throw IOException("Ya tienes la última versión publicada.")
                AppUpdates.download(this, release)
            }
            main.post {
                downloadInProgress = false
                if (isDestroyed) return@post
                preparation.fold(
                    onSuccess = {
                        try {
                            val permissionNeeded = !packageManager.canRequestPackageInstalls()
                            if (permissionNeeded) {
                                waitingForInstallPermission = true
                                installPermission.launch(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                    Uri.parse("package:$packageName")))
                            } else {
                                openSystemInstaller()
                            }
                            reply.postMessage(response.put("result", JSONObject()
                                .put("permissionNeeded", permissionNeeded)).toString())
                        } catch (_: Exception) {
                            waitingForInstallPermission = false
                            reply.postMessage(response.put("error",
                                "Android no pudo abrir el instalador.").toString())
                        }
                    },
                    onFailure = { error ->
                        val message = if (error is IOException && error.javaClass == IOException::class.java) {
                            error.message ?: "No se pudo preparar la actualización."
                        } else "No se pudo descargar la actualización. Comprueba tu conexión y vuelve a intentar."
                        reply.postMessage(response.put("error", message).toString())
                    }
                )
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun openSystemInstaller() {
        val uri = FileProvider.getUriForFile(this, "$packageName.updates", AppUpdates.preparedApk(this))
        val intent = Intent(Intent.ACTION_INSTALL_PACKAGE, uri)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        startActivity(intent)
    }

    private fun updateMessage(message: String) {
        if (::web.isInitialized && !isDestroyed) {
            web.evaluateJavascript("window.relPWA?.message(${JSONObject.quote(message)})", null)
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        outState.putBoolean("awaiting-apk-install", waitingForInstallPermission)
        val pickerActive = fileCallback != null || waitingForFilePicker || awaitingPickerResult || pendingPickedFile != null
        outState.putBoolean("awaiting-file-picker", fileCallback != null || waitingForFilePicker || awaitingPickerResult)
        if (pickerActive) {
            if (pickerReturnPath.isEmpty() && ::web.isInitialized) {
                pickerReturnPath = safeReturnPath(web.url)
            }
            if (pickerReturnPath.isNotEmpty()) outState.putString("picker-return-path", pickerReturnPath)
            pendingPickerContext?.let { outState.putString("picker-context", it) }
        }
        pendingPickedFile?.let { outState.putString("pending-picked-file", it.toString()) }
        super.onSaveInstanceState(outState)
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
            waitingForFilePicker = false
            val values = if(result==RESULT_OK) data?.clipData?.let { clip -> Array(clip.itemCount) { clip.getItemAt(it).uri } } ?: data?.data?.let { arrayOf(it) } else null
            val activeCallback = fileCallback
            fileCallback = null
            if (activeCallback != null) {
                awaitingPickerResult = false
                pickerRecreated = false
                pendingPickedFile = null
                pickerReturnPath = ""
                pendingPickerContext = null
                activeCallback.onReceiveValue(values)
                main.post {
                    if (::web.isInitialized && !isDestroyed) {
                        web.evaluateJavascript("window.dispatchEvent(new Event('planos-picker-closed'))", null)
                    }
                }
            } else {
                pickerRecreated = true
                awaitingPickerResult = true
                val chosenUris = values?.take(5).orEmpty()
                if (result == RESULT_OK && chosenUris.isNotEmpty()) {
                    pickerExecutor.execute {
                        val stagedFiles = JSONArray()
                        val maxBytes = 25 * 1024 * 1024L
                        for (chosenUri in chosenUris) {
                            val token = UUID.randomUUID().toString().replace("-", "")
                            val staged = File(pendingPickerDir(), "$token.bin")
                            val entry = runCatching {
                                val name = contentResolver.query(chosenUri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
                                    if (cursor.moveToFirst()) cursor.getString(0) else null
                                } ?: "archivo"
                                val mime = contentResolver.getType(chosenUri) ?: "application/octet-stream"
                                var total = 0L
                                contentResolver.openInputStream(chosenUri)?.use { input ->
                                    staged.outputStream().buffered().use { output ->
                                        val buf = ByteArray(64 * 1024)
                                        while (true) {
                                            val read = input.read(buf)
                                            if (read < 0) break
                                            total += read
                                            if (total > maxBytes) throw IOException("File too large")
                                            output.write(buf, 0, read)
                                        }
                                    }
                                } ?: throw IOException("Unavailable")
                                JSONObject()
                                    .put("token", token)
                                    .put("name", name)
                                    .put("mime", mime)
                                    .put("size", total)
                                    .put("url", "/__picked_file/$token")
                            }.getOrElse {
                                staged.delete()
                                null
                            }
                            if (entry != null) stagedFiles.put(entry)
                        }
                        val info = if (stagedFiles.length() > 0) {
                            JSONObject(stagedFiles.getJSONObject(0).toString()).put("files", stagedFiles)
                        } else {
                            JSONObject().put("cancelled", true)
                        }
                        pendingPickedFile = info
                        awaitingPickerResult = false
                        main.post {
                            if (::web.isInitialized && !isDestroyed) {
                                web.evaluateJavascript("window.dispatchEvent(new Event('planos-picked-file-ready'))", null)
                            }
                        }
                    }
                } else {
                    pickerExecutor.execute {
                        pendingPickedFile = JSONObject().put("cancelled", true)
                        awaitingPickerResult = false
                        main.post {
                            if (::web.isInitialized && !isDestroyed) {
                                web.evaluateJavascript("window.dispatchEvent(new Event('planos-picked-file-ready'))", null)
                            }
                        }
                    }
                }
            }
        }
        if(request==32 && result==RESULT_OK) {
            val uri=data?.data; val source=exportFile; exportFile=null
            if(uri!=null && source!=null) executor.execute { contentResolver.openOutputStream(uri)?.use { out -> source.inputStream().use { it.copyTo(out) } } }
        }
    }
    override fun onConfigurationChanged(config: Configuration) { super.onConfigurationChanged(config) }
    override fun onDestroy() {
        foregroundActive = false
        stopForegroundInboxPolling()
        executor.shutdownNow()
        updatesExecutor.shutdownNow()
        pickerExecutor.shutdownNow()
        inboxPollExecutor.shutdownNow()
        fileCallback?.onReceiveValue(null)
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }
}

private class LimitedStream(input: InputStream, private var remaining: Long): FilterInputStream(input) {
    override fun read(): Int { if(remaining<=0) return -1; val value=super.read(); if(value>=0) remaining--; return value }
    override fun read(bytes: ByteArray, offset: Int, length: Int): Int { if(remaining<=0) return -1; val n=super.read(bytes,offset,minOf(length.toLong(),remaining).toInt()); if(n>0) remaining-=n; return n }
}
