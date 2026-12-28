package cl.planos.local

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ImageDecoder
import android.os.Build
import com.chaquo.python.Python
import com.chaquo.python.PyObject
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer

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
    @JvmStatic fun decodeImageToJpeg(data: ByteArray, maxDim: Int, maxBytes: Int): ByteArray? {
        if (data.isEmpty() || maxDim <= 0 || maxBytes <= 0) return null
        val decoded: Bitmap = try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                val source = ImageDecoder.createSource(ByteBuffer.wrap(data))
                ImageDecoder.decodeBitmap(source) { decoder, info, _ ->
                    decoder.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
                    val w = info.size.width
                    val h = info.size.height
                    if (w > maxDim || h > maxDim) {
                        val scale = minOf(maxDim.toFloat() / w, maxDim.toFloat() / h)
                        decoder.setTargetSize(maxOf(1, (w * scale).toInt()), maxOf(1, (h * scale).toInt()))
                    }
                }
            } else {
                val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                BitmapFactory.decodeByteArray(data, 0, data.size, bounds)
                var sample = 1
                while (bounds.outWidth / sample > maxDim * 2 || bounds.outHeight / sample > maxDim * 2) {
                    sample *= 2
                }
                val opts = BitmapFactory.Options().apply {
                    inSampleSize = sample
                    inPreferredConfig = Bitmap.Config.ARGB_8888
                }
                BitmapFactory.decodeByteArray(data, 0, data.size, opts) ?: return null
            }
        } catch (_: Exception) {
            return null
        }
        var current = decoded
        try {
            if (current.width > maxDim || current.height > maxDim) {
                val scale = minOf(maxDim.toFloat() / current.width, maxDim.toFloat() / current.height)
                val tw = maxOf(1, (current.width * scale).toInt())
                val th = maxOf(1, (current.height * scale).toInt())
                val scaled = Bitmap.createScaledBitmap(current, tw, th, true)
                if (scaled !== current) {
                    current.recycle()
                    current = scaled
                }
            }
            val rgb = Bitmap.createBitmap(current.width, current.height, Bitmap.Config.ARGB_8888)
            try {
                val canvas = Canvas(rgb)
                canvas.drawColor(Color.WHITE)
                canvas.drawBitmap(current, 0f, 0f, null)
                val qualities = intArrayOf(85, 72, 60, 48)
                for (q in qualities) {
                    val out = ByteArrayOutputStream()
                    rgb.compress(Bitmap.CompressFormat.JPEG, q, out)
                    val bytes = out.toByteArray()
                    if (bytes.size <= maxBytes) return bytes
                }
                val smallerDim = minOf(1024, maxDim)
                if (rgb.width > smallerDim || rgb.height > smallerDim) {
                    val scale = minOf(smallerDim.toFloat() / rgb.width, smallerDim.toFloat() / rgb.height)
                    val small = Bitmap.createScaledBitmap(
                        rgb,
                        maxOf(1, (rgb.width * scale).toInt()),
                        maxOf(1, (rgb.height * scale).toInt()),
                        true,
                    )
                    try {
                        val out = ByteArrayOutputStream()
                        small.compress(Bitmap.CompressFormat.JPEG, 48, out)
                        val bytes = out.toByteArray()
                        if (bytes.size <= maxBytes) return bytes
                    } finally {
                        if (small !== rgb) small.recycle()
                    }
                }
                return null
            } finally {
                rgb.recycle()
            }
        } catch (_: Exception) {
            return null
        } finally {
            if (!current.isRecycled) current.recycle()
        }
    }
}
