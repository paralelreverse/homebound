package io.github.homebound.backup

import android.content.Context
import android.text.format.DateUtils
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Category
import io.github.homebound.data.Settings
import io.github.homebound.util.Permissions
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit

data class Warning(val id: String, val title: String, val text: String)

/**
 * Notices when backups quietly stop: no complete backup for days, no access to files any more, or a problem with the
 * PC's drives (which the PC reports at every backup). Each problem gives one notification, and another one every week
 * while it lasts. The check runs twice a day without needing Wi-Fi or the PC.
 */
object Warnings {
    private const val WORK = "homebound-warnings"
    private const val DAY = DateUtils.DAY_IN_MILLIS

    fun setup(ctx: Context) {
        val wm = WorkManager.getInstance(ctx)
        if (!Settings(ctx).isPaired) { wm.cancelUniqueWork(WORK); return }
        val work = PeriodicWorkRequestBuilder<WarningsWorker>(12, TimeUnit.HOURS).build()
        wm.enqueueUniquePeriodicWork(WORK, ExistingPeriodicWorkPolicy.KEEP, work)
    }

    /** The problems there are now. */
    fun current(ctx: Context): List<Warning> {
        val s = Settings(ctx)
        if (!s.isPaired) return emptyList()
        val out = ArrayList<Warning>()
        val now = System.currentTimeMillis()
        // Phones paired before this version don't know when that was: count from today.
        if (s.pairedAt == 0L || s.pairedAt > now) s.pairedAt = now
        if (filesLeftOut(ctx)) {
            out += Warning("storage", "Photos and files aren't backed up",
                "Proto-link may not read them. Open the app and allow “All files access”.")
        }
        val idle = (now - maxOf(s.lastBackup, s.pairedAt)) / DAY
        if (s.warnAfterDays > 0 && idle >= s.warnAfterDays) {
            val why = when {
                !s.autoBackup -> "Automatic backup is switched off."
                s.lastErrorAt > s.lastBackup -> "The last try failed: ${s.lastResult}"
                else -> "This phone didn't find ${s.serverName}. When you're at home, check that the PC is on and " +
                    "Proto-link is running there."
            }
            out += Warning("stale", if (s.lastBackup == 0L) "This phone has never been backed up"
                else "No backup for ${if (idle == 1L) "1 day" else "$idle days"}", why)
        }
        val fromPc = runCatching { JSONArray(s.pcWarnings) }.getOrElse { JSONArray() }
        for (i in 0 until fromPc.length()) {
            val o = fromPc.getJSONObject(i)
            out += Warning("pc:" + o.getString("id"), "${s.serverName}: ${o.getString("title")}", o.optString("text"))
        }
        return out
    }

    /** Shows a notification for new problems, and takes it away once there are none. */
    fun check(ctx: Context) {
        val s = Settings(ctx)
        val notifications = Notifications(ctx)
        val found = current(ctx)
        val now = System.currentTimeMillis()
        val told = runCatching { JSONObject(s.warningsTold) }.getOrElse { JSONObject() }
        val new = found.filter { now - told.optLong(it.id) !in 0 until 7 * DAY }
        // A solved problem that comes back is told again, but not several times a day.
        val keep = JSONObject()
        for (id in told.keys()) if (found.any { it.id == id } || now - told.getLong(id) in 0 until DAY) keep.put(id, told.getLong(id))
        val solved = told.keys().asSequence().any { id -> found.none { it.id == id } }
        for (w in new) { keep.put(w.id, now); ActivityLog.add(ctx, "${w.title}. ${w.text}") }
        if (found.isEmpty() || !s.warnings) notifications.cancelWarning()
        // One of several problems was solved: name only the others, unless the user already swiped it away.
        else if (new.isNotEmpty() || (solved && notifications.warningShown())) notifications.warning(found)
        s.warningsTold = keep.toString()
    }

    /** What the PC said at the start of a backup. */
    fun fromPc(ctx: Context, start: JSONObject) {
        val s = Settings(ctx)
        s.pcWarnings = (start.optJSONArray("warnings") ?: JSONArray()).toString()
        s.warnAfterDays = start.optInt("warn_after_days", 7)
    }

    private val FILE_CATEGORIES = setOf(Category.PHOTOS, Category.VIDEOS, Category.MUSIC, Category.FILES)

    /** Photos or files should be backed up, but the app may not read them. */
    fun filesLeftOut(ctx: Context) = !Permissions.hasStorage(ctx) && Settings(ctx).let { s -> FILE_CATEGORIES.any { s.isEnabled(it) } }
}

class WarningsWorker(ctx: Context, params: WorkerParameters) : Worker(ctx, params) {
    override fun doWork(): Result {
        Warnings.check(applicationContext)
        return Result.success()
    }
}
