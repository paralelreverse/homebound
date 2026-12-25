package io.github.homebound.backup

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.work.ForegroundInfo
import io.github.homebound.MainActivity
import io.github.homebound.R
import io.github.homebound.util.Permissions

class Notifications(private val ctx: Context) {
    companion object {
        const val CHANNEL_PROGRESS = "progress"
        const val CHANNEL_RESULTS = "results"
        const val ID_PROGRESS = 1
        const val ID_RESULT = 2
        const val CHANNEL_LINK = "link"
        const val CHANNEL_RING = "ring"
        const val ID_LINK = 3
        const val ID_RING = 4
        const val CHANNEL_WARNINGS = "warnings"
        const val ID_WARNING = 5
        const val ID_TEXT = 6
        const val ID_VERSION = 7

        fun createChannels(ctx: Context) {
            val nm = ctx.getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(NotificationChannel(CHANNEL_PROGRESS, ctx.getString(R.string.channel_progress),
                NotificationManager.IMPORTANCE_LOW))
            nm.createNotificationChannel(NotificationChannel(CHANNEL_RESULTS, ctx.getString(R.string.channel_results),
                NotificationManager.IMPORTANCE_DEFAULT))
            nm.createNotificationChannel(NotificationChannel(CHANNEL_WARNINGS, ctx.getString(R.string.channel_warnings),
                NotificationManager.IMPORTANCE_DEFAULT))
            nm.createNotificationChannel(NotificationChannel(CHANNEL_LINK, ctx.getString(R.string.channel_link),
                NotificationManager.IMPORTANCE_MIN))
            nm.createNotificationChannel(NotificationChannel(CHANNEL_RING, ctx.getString(R.string.channel_ring),
                NotificationManager.IMPORTANCE_HIGH).apply { setSound(null, null) })
        }
    }

    private fun openApp(): PendingIntent = PendingIntent.getActivity(
        ctx, 0, Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    fun progress(p: Progress): Notification {
        val b = NotificationCompat.Builder(ctx, CHANNEL_PROGRESS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(p.phase)
            .setContentText(
                if (p.total > 0) "${p.done} of ${p.total} · ${formatBytes(p.bytesDone)} of ${formatBytes(p.bytesTotal)}"
                else p.detail)
            .setSubText(if (p.total > 0) p.detail else null)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setContentIntent(openApp())
        when {
            p.bytesTotal > 0 -> b.setProgress(1000, (p.bytesDone * 1000 / p.bytesTotal).toInt().coerceIn(0, 1000), false)
            else -> b.setProgress(0, 0, true)
        }
        return b.build()
    }

    fun foregroundInfo(p: Progress): ForegroundInfo =
        if (Build.VERSION.SDK_INT >= 29) ForegroundInfo(ID_PROGRESS, progress(p), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        else ForegroundInfo(ID_PROGRESS, progress(p))

    @SuppressLint("MissingPermission")
    fun update(p: Progress) {
        if (Permissions.hasNotifications(ctx)) NotificationManagerCompat.from(ctx).notify(ID_PROGRESS, progress(p))
    }

    /** One notification for everything that is wrong now. */
    @SuppressLint("MissingPermission")
    fun warning(warnings: List<Warning>) {
        if (!Permissions.hasNotifications(ctx)) return
        val first = warnings.first()
        val all = if (warnings.size == 1) first.text
            else first.text + warnings.drop(1).joinToString("") { "\n\n${it.title}\n${it.text}" }
        val n = NotificationCompat.Builder(ctx, CHANNEL_WARNINGS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(first.title)
            .setContentText(first.text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(all))
            .setAutoCancel(true)
            .setContentIntent(openApp())
            .build()
        NotificationManagerCompat.from(ctx).notify(ID_WARNING, n)
    }

    /** Tapping it opens the download page. */
    @SuppressLint("MissingPermission")
    fun newVersion(version: String) {
        if (!Permissions.hasNotifications(ctx)) return
        val n = NotificationCompat.Builder(ctx, CHANNEL_RESULTS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle("Proto-link $version is out")
            .setContentText("Tap to see what is new and to download it.")
            .setAutoCancel(true)
            .setContentIntent(PendingIntent.getActivity(ctx, ID_VERSION, NewVersion.page(version),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT))
            .build()
        NotificationManagerCompat.from(ctx).notify(ID_VERSION, n)
    }

    fun warningShown() = ctx.getSystemService(android.app.NotificationManager::class.java).activeNotifications.any { it.id == ID_WARNING }

    fun cancelWarning() = NotificationManagerCompat.from(ctx).cancel(ID_WARNING)

    @SuppressLint("MissingPermission")
    fun result(title: String, text: String, id: Int = ID_RESULT) {
        if (!Permissions.hasNotifications(ctx)) return
        val n = NotificationCompat.Builder(ctx, CHANNEL_RESULTS)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setAutoCancel(true)
            .setContentIntent(openApp())
            .build()
        NotificationManagerCompat.from(ctx).notify(id, n)
    }
}
