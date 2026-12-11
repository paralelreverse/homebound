package io.github.homebound.restore

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import androidx.core.content.IntentCompat
import io.github.homebound.data.ActivityLog
import kotlinx.coroutines.flow.MutableStateFlow
import java.io.File

/**
 * Reinstalls backed-up apps one after another with Android's package installer (split APKs
 * included).  Android shows its own "Do you want to install…?" screen for each app; that is
 * required for apps that aren't a store.  App data isn't part of an APK and isn't restored.
 */
object AppReinstaller {
    /** Package being installed right now (null when idle), for the UI. */
    val current = MutableStateFlow<String?>(null)
    private var installed = 0
    private var failed = 0

    fun canInstall(ctx: Context) = ctx.packageManager.canRequestPackageInstalls()

    fun start(ctx: Context) {
        if (current.value != null) return
        installed = 0
        failed = 0
        next(ctx.applicationContext)
    }

    fun next(ctx: Context) {
        val state = RestoreState(ctx)
        val apps = state.pendingApps
        if (apps.length() == 0) {
            current.value = null
            state.markDone(RestoreState.STEP_APPS, "$installed apps reinstalled" + if (failed > 0) ", $failed failed or skipped" else "")
            return
        }
        val app = apps.getJSONObject(0)
        val pkg = app.getString("package")
        current.value = app.optString("label", pkg)
        val apkPaths = app.getJSONArray("apks")
        val files = (0 until apkPaths.length()).map { File(apkPaths.getString(it)) }
        if (files.isEmpty() || files.any { !it.exists() }) {
            failed++
            state.removeApp(pkg)
            next(ctx)
            return
        }
        try {
            val pi = ctx.packageManager.packageInstaller
            val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
                setAppPackageName(pkg)
                setSize(files.sumOf { it.length() })
                if (Build.VERSION.SDK_INT >= 26) setInstallReason(android.content.pm.PackageManager.INSTALL_REASON_DEVICE_RESTORE)
            }
            val id = pi.createSession(params)
            pi.openSession(id).use { session ->
                for (f in files) {
                    session.openWrite(f.name, 0, f.length()).use { out ->
                        f.inputStream().use { it.copyTo(out, 1 shl 20) }
                        session.fsync(out)
                    }
                }
                val intent = Intent(ctx, InstallResultReceiver::class.java).putExtra("package", pkg)
                val flags = PendingIntent.FLAG_UPDATE_CURRENT or
                    (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
                session.commit(PendingIntent.getBroadcast(ctx, id, intent, flags).intentSender)
            }
        } catch (e: Exception) {
            ActivityLog.add(ctx, "Could not reinstall ${current.value}: ${e.message}")
            failed++
            state.removeApp(pkg)
            next(ctx)
        }
    }

    internal fun finished(ctx: Context, pkg: String, ok: Boolean, message: String?) {
        if (ok) installed++ else {
            failed++
            ActivityLog.add(ctx, "${current.value ?: pkg} was not reinstalled" + (message?.let { ": $it" } ?: ""))
        }
        RestoreState(ctx).removeApp(pkg)
        next(ctx)
    }
}

/** Receives the package installer's answers. */
class InstallResultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val pkg = intent.getStringExtra("package") ?: return
        when (intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                // Android's confirmation screen; the user is in our app, so it may be shown now.
                val confirm = IntentCompat.getParcelableExtra(intent, Intent.EXTRA_INTENT, Intent::class.java) ?: return
                context.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
            PackageInstaller.STATUS_SUCCESS -> AppReinstaller.finished(context, pkg, true, null)
            PackageInstaller.STATUS_FAILURE_ABORTED -> AppReinstaller.finished(context, pkg, false, "cancelled")
            else -> AppReinstaller.finished(context, pkg, false,
                intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE))
        }
    }
}
