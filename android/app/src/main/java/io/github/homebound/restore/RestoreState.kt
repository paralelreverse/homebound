package io.github.homebound.restore

import android.content.Context
import android.content.SharedPreferences
import androidx.core.content.edit
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * Where a restore stands.  The file part runs in the background; messages, contacts and apps need
 * the user (Android asks them to confirm), so they are offered as steps afterwards.
 */
class RestoreState(context: Context) {
    private val ctx = context.applicationContext
    private val p: SharedPreferences = ctx.getSharedPreferences("restore", Context.MODE_PRIVATE)

    companion object {
        const val STEP_CALLS = "calls"
        const val STEP_CALENDAR = "calendar"
        const val STEP_CONTACTS = "contacts"
        const val STEP_MESSAGES = "messages"
        const val STEP_APPS = "apps"
    }

    /** Folder for downloaded exports and APKs until their step is done. */
    val dir: File get() = File(ctx.filesDir, "restore").apply { mkdirs() }

    var sourceId: String
        get() = p.getString("source_id", "")!!
        set(v) = p.edit { putString("source_id", v) }
    var sourceName: String
        get() = p.getString("source_name", "")!!
        set(v) = p.edit { putString("source_name", v) }
    /** The file part finished (successfully or not); the steps below are what's left. */
    var filesFinished: Boolean
        get() = p.getBoolean("files_finished", false)
        set(v) = p.edit { putBoolean("files_finished", v) }
    var summary: String
        get() = p.getString("summary", "")!!
        set(v) = p.edit { putString("summary", v) }
    /** Default SMS app before we asked to become it, to hand the role back afterwards. */
    var previousSmsApp: String
        get() = p.getString("previous_sms", "")!!
        set(v) = p.edit { putString("previous_sms", v) }

    val active get() = sourceId.isNotEmpty()

    // A step is "pending" while its file is waiting here, then "done" with a short result line.
    fun stepFile(step: String): File = when (step) {
        STEP_CALLS -> File(dir, "calls.xml")
        STEP_CALENDAR -> File(dir, "calendar.ics")
        STEP_CONTACTS -> File(dir, "contacts.vcf")
        STEP_MESSAGES -> File(dir, "sms.xml")
        else -> File(dir, "apps.json")
    }

    /** The single files the user picked, as the PC described them. */
    val pickedFile: File get() = File(dir, "picked.json")

    fun isPending(step: String) = stepFile(step).exists() && !isDone(step)
    fun isDone(step: String) = p.contains("done_$step")
    fun result(step: String): String = p.getString("done_$step", "")!!
    fun markDone(step: String, result: String) = p.edit { putString("done_$step", result) }

    /** Apps waiting to be reinstalled: [{package, label, apks: [file paths]}]. */
    var pendingApps: JSONArray
        get() = runCatching { JSONArray(p.getString("apps", "[]")) }.getOrElse { JSONArray() }
        set(v) = p.edit { putString("apps", v.toString()) }

    fun removeApp(pkg: String) {
        val left = JSONArray()
        val all = pendingApps
        for (i in 0 until all.length()) {
            val a = all.getJSONObject(i)
            if (a.getString("package") == pkg) {
                val apks = a.getJSONArray("apks")
                for (j in 0 until apks.length()) File(apks.getString(j)).delete()
                File(dir, "apps/$pkg").delete()
            } else {
                left.put(a)
            }
        }
        pendingApps = left
    }

    fun start(sourceId: String, sourceName: String) {
        clear()
        p.edit { putString("source_id", sourceId); putString("source_name", sourceName) }
    }

    fun clear() {
        dir.deleteRecursively()
        p.edit { clear() }
    }

    fun appEntry(pkg: String, label: String, apks: List<File>): JSONObject =
        JSONObject().put("package", pkg).put("label", label).put("apks", JSONArray(apks.map { it.absolutePath }))
}
