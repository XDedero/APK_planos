package cl.planos.local

import android.content.Context
import androidx.work.*
import org.json.JSONObject
import java.util.concurrent.TimeUnit

class SyncWorker(context: Context, params: WorkerParameters): Worker(context, params) {
    override fun doWork(): Result = try {
        val state = JSONObject(LocalEngine.synchronize(applicationContext))
        if (state.optBoolean("retry")) Result.retry() else Result.success()
    } catch (_: Exception) { Result.retry() }
    companion object {
        fun schedule(context: Context) {
            val work = OneTimeWorkRequestBuilder<SyncWorker>()
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS).build()
            WorkManager.getInstance(context).enqueueUniqueWork("planos-sync", ExistingWorkPolicy.KEEP, work)
        }
    }
}
