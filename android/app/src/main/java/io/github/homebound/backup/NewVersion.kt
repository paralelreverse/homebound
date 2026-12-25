package io.github.homebound.backup

import android.content.Context
import android.content.Intent
import android.net.Uri
import io.github.homebound.data.Settings
import org.json.JSONObject

/**
 * Tells the user once when a newer version is out. The PC asks GitHub once a day and says at each backup which version is
 * the newest one it knows; the phone doesn't ask anyone itself. The user downloads and installs it.
 */
object NewVersion {
    // Keep in step with RELEASES_PAGE in linux/homebound/__init__.py.
    private const val PAGE = "https://github.com/paralelreverse/homebound/releases"

    private fun number(v: String): List<Int>? =
        Regex("""(\d{1,6})\.(\d{1,6})\.(\d{1,6})""").matchEntire(v)?.groupValues?.drop(1)?.map { it.toInt() }

    fun isNewer(a: String, than: String): Boolean {
        val x = number(a) ?: return false
        val y = number(than) ?: return false
        return x.zip(y).firstOrNull { (i, j) -> i != j }?.let { (i, j) -> i > j } ?: false
    }

    fun installed(ctx: Context): String = ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName ?: ""

    /** The version that is newer than this app, or null. */
    fun available(ctx: Context): String? = Settings(ctx).latestVersion.takeIf { isNewer(it, installed(ctx)) }

    /** What the PC said at the start of a backup. */
    fun fromPc(ctx: Context, start: JSONObject) {
        val s = Settings(ctx)
        s.latestVersion = start.optString("latest_version")
        val v = available(ctx) ?: return
        if (s.versionTold == v) return
        s.versionTold = v
        Notifications(ctx).newVersion(v)
    }

    fun page(version: String): Intent =
        Intent(Intent.ACTION_VIEW, Uri.parse("$PAGE/tag/v$version")).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
}
