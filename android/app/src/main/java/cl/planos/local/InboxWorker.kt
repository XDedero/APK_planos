package cl.planos.local

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.os.Build
import androidx.work.*
import org.json.JSONObject
import java.util.concurrent.TimeUnit

class InboxWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result = synchronized(pollLock) {
        val context = applicationContext
        val prefs = preferences(context)
        val manager = context.getSystemService(NotificationManager::class.java)
        val (pollGeneration, previousOwner, revision) = synchronized(deliveryLock) {
            if (isStopped || !isActive(context)) return Result.success()
            manager.cancel(104) // Remove the summary posted by earlier versions.
            Triple(generation, prefs.getString("owner", "").orEmpty(), prefs.getString("revision", "").orEmpty())
        }
        try {
            val response = JSONObject(LocalEngine.noticeEvents(context, previousOwner, revision))
            synchronized(deliveryLock) {
                if (isStopped || pollGeneration != generation || !isActive(context)) return Result.success()
                val owner = response.optString("owner")
                if (owner != previousOwner) manager.cancelAll()
                if (owner.isEmpty()) {
                    clearDelivery(prefs)
                    return Result.success()
                }
                val items = response.optJSONArray("events") ?: return Result.success()
                if (items.length() > 0) {
                    manager.createNotificationChannel(NotificationChannel(CHANNEL, "Mantenciones y avisos", NotificationManager.IMPORTANCE_DEFAULT))
                }
                val old = if (owner == previousOwner) prefs.getStringSet("seen", emptySet()) ?: emptySet() else emptySet()
                val current = mutableSetOf<String>()
                for (index in 0 until items.length()) {
                    val item = items.getJSONObject(index)
                    val id = item.getString("id")
                    current.add(id)
                    if (id !in old) publish(context, manager, item)
                }
                prefs.edit().putString("owner", owner).putString("revision", response.getString("revision"))
                    .putStringSet("seen", current).apply()
            }
            Result.success()
        } catch (_: Exception) {
            Result.retry()
        }
    }

    private fun publish(context: Context, manager: NotificationManager, item: JSONObject) {
        val intent = Intent(context, MainActivity::class.java).setAction(OPEN_INBOX)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        val open = PendingIntent.getActivity(context, 1, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val body = item.getString("body")
        val notification = Notification.Builder(context, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle(item.getString("title"))
            .setContentText(body)
            .setStyle(Notification.BigTextStyle().bigText(body))
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setOnlyAlertOnce(true)
            .setAutoCancel(true)
            .setContentIntent(open)
            .build()
        manager.notify(item.getString("id"), 104, notification)
    }

    companion object {
        const val OPEN_INBOX = "cl.planos.local.OPEN_INBOX"
        const val CHANNEL = "planos-inbox"
        private const val PERIODIC = "planos-inbox-periodic"
        private const val IMMEDIATE = "planos-inbox-now"
        private val pollLock = Any()
        private val deliveryLock = Any()
        private var generation = 0L
        private val connection = Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()

        fun preferences(context: Context): SharedPreferences =
            context.getSharedPreferences("inbox-delivery", Context.MODE_PRIVATE)

        private fun enabled(prefs: SharedPreferences): Boolean = prefs.getBoolean("enabled", prefs.contains("owner"))

        fun needsPermission(context: Context): Boolean = Build.VERSION.SDK_INT >= 33 &&
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED

        fun isAllowed(context: Context): Boolean {
            val manager = context.getSystemService(NotificationManager::class.java)
            return !needsPermission(context) && manager.areNotificationsEnabled() &&
                manager.getNotificationChannel(CHANNEL)?.importance != NotificationManager.IMPORTANCE_NONE
        }

        fun isActive(context: Context): Boolean = enabled(preferences(context)) && isAllowed(context)

        fun setEnabled(context: Context, enable: Boolean) = synchronized(deliveryLock) {
            val prefs = preferences(context)
            if (enabled(prefs) != enable) generation++
            prefs.edit().putBoolean("enabled", enable).apply()
            if (enable) {
                schedule(context)
            } else {
                val work = WorkManager.getInstance(context)
                work.cancelUniqueWork(PERIODIC)
                work.cancelUniqueWork(IMMEDIATE)
                context.getSystemService(NotificationManager::class.java).cancelAll()
            }
        }

        fun schedule(context: Context) {
            synchronized(deliveryLock) {
                if (!isActive(context)) return
                val work = WorkManager.getInstance(context)
                work.enqueueUniquePeriodicWork(PERIODIC, ExistingPeriodicWorkPolicy.KEEP,
                    PeriodicWorkRequestBuilder<InboxWorker>(15, TimeUnit.MINUTES).setConstraints(connection).build())
                work.enqueueUniqueWork(IMMEDIATE, ExistingWorkPolicy.KEEP,
                    OneTimeWorkRequestBuilder<InboxWorker>().setConstraints(connection).build())
            }
        }

        private fun clearDelivery(prefs: SharedPreferences) {
            prefs.edit().putBoolean("enabled", enabled(prefs)).remove("owner").remove("revision").remove("seen").apply()
        }

        fun clear(context: Context) = synchronized(deliveryLock) {
            generation++
            clearDelivery(preferences(context))
            WorkManager.getInstance(context).cancelUniqueWork(IMMEDIATE)
            context.getSystemService(NotificationManager::class.java).cancelAll()
        }
    }
}
