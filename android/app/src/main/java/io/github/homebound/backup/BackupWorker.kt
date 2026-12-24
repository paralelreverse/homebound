package io.github.homebound.backup

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.ForegroundInfo
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Settings
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/** Runs a backup.  Scheduled when Wi-Fi connects, hourly as a fallback, or by "Back up now". */
class BackupWorker(ctx: Context, params: WorkerParameters) : CoroutineWorker(ctx, params) {

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val ctx = applicationContext
        val settings = Settings(ctx)
        if (!settings.isPaired) return@withContext Result.success()
        val manual = inputData.getBoolean(KEY_MANUAL, false)
        settings.lastAttempt = System.currentTimeMillis()
        val notifications = Notifications(ctx)
        var foreground = false

        val engine = BackupEngine(ctx, manual, cancelled = { isStopped }) { p ->
            setProgressAsync(workDataOf(
                "phase" to p.phase, "detail" to p.detail, "done" to p.done, "total" to p.total,
                "bytesDone" to p.bytesDone, "bytesTotal" to p.bytesTotal))
            if (foreground) notifications.update(p)
        }
        val outcome = engine.run(onServerFound = {
            // Only show the ongoing notification once we know we're home.
            try {
                setForegroundAsync(notifications.foregroundInfo(Progress("Backing up to ${settings.serverName}"))).get()
                foreground = true
            } catch (e: Exception) {
                // Android may refuse to start a foreground service from the background (e.g. when battery
                // optimisation is on). The backup still runs; if it is cut short it resumes next time.
                ActivityLog.add(ctx, "Running without a notification (allow “unrestricted battery” for reliable backups)")
            }
        })
        if (!outcome.reachedServer) {
            if (manual) ActivityLog.add(ctx, outcome.summary)
            Warnings.check(ctx)
            return@withContext Result.success()
        }
        if (outcome.changed || outcome.error != null) {
            notifications.result(if (outcome.error == null) "Phone backed up" else "Backup incomplete", outcome.summary)
        }
        Warnings.check(ctx)
        if (outcome.error != null && !isStopped) Result.retry() else Result.success()
    }

    override suspend fun getForegroundInfo(): ForegroundInfo =
        Notifications(applicationContext).foregroundInfo(Progress("Backing up"))

    companion object {
        const val KEY_MANUAL = "manual"
    }
}
