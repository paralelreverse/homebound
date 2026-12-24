package io.github.homebound.trigger

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.util.Log
import androidx.core.content.IntentCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import io.github.homebound.backup.BackupWorker
import io.github.homebound.backup.Warnings
import io.github.homebound.data.Settings
import io.github.homebound.link.Link
import java.util.concurrent.TimeUnit

/**
 * How backups start without the app being open:
 *
 *  - A network callback registered with a PendingIntent: Android wakes our receiver when a Wi-Fi
 *    network becomes available, even if the app isn't running.  The receiver queues a backup that
 *    waits for an unmetered connection, and the backup first checks whether the paired PC is
 *    reachable - so it silently does nothing on other Wi-Fi networks.
 *
 *    Android delivers such a callback only once and drops the registration a few seconds later, so
 *    the receiver re-arms it 15 minutes later.  If Wi-Fi is still up then, the callback fires again
 *    straight away with the same network id, which the receiver ignores (and re-arms again); once the
 *    phone has left, the registration simply waits for the next Wi-Fi connection.
 *  - An hourly periodic job as a safety net (and to pick up new photos while you're home).
 */
object Triggers {
    private const val TAG = "Homebound"
    const val WORK_NOW = "homebound-backup"
    const val WORK_PERIODIC = "homebound-periodic"
    const val WORK_REARM = "homebound-rearm"

    private fun constraints(settings: Settings) = Constraints.Builder()
        .setRequiredNetworkType(NetworkType.UNMETERED)
        .setRequiresCharging(settings.onlyWhileCharging)
        .build()

    fun setup(ctx: Context) {
        val settings = Settings(ctx)
        Link.setup(ctx)
        Warnings.setup(ctx)
        if (settings.wantsWifi) registerWifiCallback(ctx)
        if (!settings.isPaired || !settings.autoBackup) {
            cancelAutomatic(ctx)
            return
        }
        val periodic = PeriodicWorkRequestBuilder<BackupWorker>(1, TimeUnit.HOURS)
            .setConstraints(constraints(settings))
            .build()
        WorkManager.getInstance(ctx).enqueueUniquePeriodicWork(WORK_PERIODIC, ExistingPeriodicWorkPolicy.UPDATE, periodic)
    }

    fun cancelAutomatic(ctx: Context) {
        WorkManager.getInstance(ctx).cancelUniqueWork(WORK_PERIODIC)
        if (Settings(ctx).wantsWifi) return  // the phone link still uses the Wi-Fi trigger
        WorkManager.getInstance(ctx).cancelUniqueWork(WORK_REARM)
        runCatching {
            ctx.getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(wifiIntent(ctx))
        }
    }

    private fun wifiIntent(ctx: Context): PendingIntent {
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or
            (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0) // system adds the network extra
        return PendingIntent.getBroadcast(ctx, 1, Intent(ctx, WifiReceiver::class.java), flags)
    }

    /** Re-register the Wi-Fi callback later (Android drops it after delivering it once). */
    fun scheduleRearm(ctx: Context) {
        val work = OneTimeWorkRequestBuilder<RearmWorker>().setInitialDelay(15, TimeUnit.MINUTES).build()
        // REPLACE, not KEEP: the re-arm worker that triggered this delivery may still be "running".
        WorkManager.getInstance(ctx).enqueueUniqueWork(WORK_REARM, ExistingWorkPolicy.REPLACE, work)
    }

    fun registerWifiCallback(ctx: Context) {
        val request = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) // home LAN may have no internet
            .build()
        runCatching {
            ctx.getSystemService(ConnectivityManager::class.java).registerNetworkCallback(request, wifiIntent(ctx))
        }.onSuccess { Log.i(TAG, "Wi-Fi trigger registered") }
            .onFailure { Log.w(TAG, "Could not register the Wi-Fi trigger", it) }
    }

    /** Queue a backup.  Automatic ones wait a few seconds so the Wi-Fi connection can settle. */
    fun backupNow(ctx: Context, manual: Boolean) {
        val settings = Settings(ctx)
        val builder = OneTimeWorkRequestBuilder<BackupWorker>()
            .setInputData(workDataOf(BackupWorker.KEY_MANUAL to manual))
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 2, TimeUnit.MINUTES)
        if (manual) {
            builder.setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
        } else {
            builder.setConstraints(constraints(settings)).setInitialDelay(15, TimeUnit.SECONDS)
        }
        WorkManager.getInstance(ctx).enqueueUniqueWork(WORK_NOW, ExistingWorkPolicy.KEEP, builder.build())
    }

    fun stop(ctx: Context) {
        WorkManager.getInstance(ctx).cancelUniqueWork(WORK_NOW)
    }
}

/** Woken by Android when a Wi-Fi network becomes available. */
class WifiReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val settings = Settings(context)
        if (!settings.wantsWifi) return
        Triggers.scheduleRearm(context)
        val network = IntentCompat.getParcelableExtra(intent, ConnectivityManager.EXTRA_NETWORK, Network::class.java)
        val id = network?.toString() ?: ""
        // Same connection as last time: this is a re-arm firing while we're still on that Wi-Fi.
        if (id.isNotEmpty() && id == settings.lastWifiNetwork) return
        settings.lastWifiNetwork = id
        Link.check(context, delaySeconds = 3)
        if (!settings.autoBackup) return
        // Wi-Fi flapping shouldn't queue a backup every few seconds.
        if (System.currentTimeMillis() - settings.lastAttempt < 3 * 60 * 1000) return
        Triggers.backupNow(context, manual = false)
    }
}

/** Puts the Wi-Fi callback back in place (see [Triggers]). */
class RearmWorker(ctx: Context, params: WorkerParameters) : Worker(ctx, params) {
    override fun doWork(): Result {
        val settings = Settings(applicationContext)
        if (settings.wantsWifi) Triggers.registerWifiCallback(applicationContext)
        return Result.success()
    }
}

/** Network callbacks don't survive a reboot or an app update: register again. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_BOOT_COMPLETED || intent.action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            // Network ids start again from scratch after a reboot.
            if (intent.action == Intent.ACTION_BOOT_COMPLETED) Settings(context).lastWifiNetwork = ""
            Triggers.setup(context)
        }
    }
}
