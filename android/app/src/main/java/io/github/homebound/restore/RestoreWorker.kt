package io.github.homebound.restore

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.ForegroundInfo
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import io.github.homebound.backup.CancelledException
import io.github.homebound.backup.Notifications
import io.github.homebound.backup.Progress
import io.github.homebound.data.ActivityLog
import io.github.homebound.net.ApiException
import io.github.homebound.trigger.Triggers
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import java.io.IOException

/** Runs the long parts of a restore in the background: the files, and later the messages. */
class RestoreWorker(ctx: Context, params: WorkerParameters) : CoroutineWorker(ctx, params) {
    companion object {
        const val WORK = "homebound-restore"
        private const val KEY_JOB = "job"

        /** [picked]: the single files to restore, if [r] isn't about whole categories. */
        fun startFiles(ctx: Context, r: RestoreRequest, picked: JSONArray? = null) {
            val state = RestoreState(ctx)
            state.start(r.sourceId, r.sourceName)
            if (picked != null) state.pickedFile.writeText(picked.toString())
            Triggers.stop(ctx) // a running backup gives way
            val work = OneTimeWorkRequestBuilder<RestoreWorker>()
                .setInputData(workDataOf(KEY_JOB to "files", "source" to r.sourceId, "name" to r.sourceName,
                    "categories" to r.categories.joinToString(","), "small" to r.smallVideos,
                    "deleted" to r.includeDeleted, "picked" to r.picked))
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                .build()
            WorkManager.getInstance(ctx).enqueueUniqueWork(WORK, ExistingWorkPolicy.REPLACE, work)
        }

        fun startMessages(ctx: Context) {
            val work = OneTimeWorkRequestBuilder<RestoreWorker>()
                .setInputData(workDataOf(KEY_JOB to "messages"))
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                .build()
            WorkManager.getInstance(ctx).enqueueUniqueWork(WORK, ExistingWorkPolicy.KEEP, work)
        }
    }

    private val notifications = Notifications(applicationContext)

    override suspend fun getForegroundInfo(): ForegroundInfo = notifications.foregroundInfo(Progress("Restoring"))

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        runCatching { setForegroundAsync(notifications.foregroundInfo(Progress("Restoring"))).get() }
        when (inputData.getString(KEY_JOB)) {
            "messages" -> messages()
            else -> files()
        }
    }

    private fun publish(p: Progress) {
        setProgressAsync(workDataOf("phase" to p.phase, "detail" to p.detail, "done" to p.done, "total" to p.total,
            "bytesDone" to p.bytesDone, "bytesTotal" to p.bytesTotal))
        notifications.update(p)
    }

    private fun files(): Result {
        val ctx = applicationContext
        val state = RestoreState(ctx)
        val request = RestoreRequest(
            inputData.getString("source")!!, inputData.getString("name") ?: "",
            inputData.getString("categories")!!.split(',').filter { it.isNotEmpty() }.toSet(),
            inputData.getBoolean("small", true), inputData.getBoolean("deleted", false),
            inputData.getBoolean("picked", false))
        return try {
            val summary = RestoreEngine(ctx, request, { isStopped }, ::publish).run()
            state.summary = summary
            state.filesFinished = true
            notifications.result("Restore finished", summary)
            // let the PC recognise everything right away (nothing is uploaded again)
            Triggers.backupNow(ctx, manual = false)
            Result.success()
        } catch (e: CancelledException) {
            state.summary = "Restore stopped. Start it again to continue where it left off."
            Result.success()
        } catch (e: ApiException) {
            state.summary = e.message ?: "The PC refused the restore"
            state.filesFinished = true
            ActivityLog.add(ctx, "Restore failed: ${e.message}")
            Result.failure()
        } catch (e: IOException) {
            state.summary = "Connection lost (${e.message}); retrying…"
            if (runAttemptCount < 5) Result.retry() else Result.failure()
        }
    }

    private fun messages(): Result {
        val ctx = applicationContext
        val state = RestoreState(ctx)
        val file = state.stepFile(RestoreState.STEP_MESSAGES)
        if (!file.exists()) return Result.success()
        return try {
            publish(Progress("Restoring messages"))
            val result = SmsRestore.restore(ctx, file) { n -> publish(Progress("Restoring messages", "$n so far")) }
            state.markDone(RestoreState.STEP_MESSAGES, result)
            ActivityLog.add(ctx, result)
            notifications.result("Messages restored", "$result. Switch your default messaging app back now.")
            Result.success()
        } catch (e: Exception) {
            state.markDone(RestoreState.STEP_MESSAGES, "Messages could not be restored: ${e.message}")
            Result.failure()
        }
    }
}
