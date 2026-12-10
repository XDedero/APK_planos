package cl.planos.local

import android.content.Context
import com.chaquo.python.Python
import com.chaquo.python.PyObject
import org.json.JSONObject

object LocalEngine {
    @Volatile private var module: PyObject? = null
    @Synchronized fun initialize(context: Context) {
        if (module != null) return
        SessionStore.initialize(context)
        val config = context.assets.open("app-config.json").bufferedReader().use { it.readText() }
        val runtime = Python.getInstance().getModule("android_runtime.engine")
        runtime.callAttr("initialize", context.filesDir.absolutePath, config)
        module = runtime
    }
    fun call(context: Context, method: String, vararg args: Any): String {
        val runtime = module ?: run {
            initialize(context)
            module!!
        }
        return runtime.callAttr(method, *args).toString()
    }
    fun response(context: Context, message: String): JSONObject = JSONObject(call(context, "dispatch", message))
    fun synchronize(context: Context): String {
        initialize(context)
        return module!!.callAttr("sync_now").toString()
    }
    fun noticeEvents(context: Context, owner: String, revision: String): String {
        initialize(context)
        return module!!.callAttr("notice_events", owner, revision).toString()
    }
}
