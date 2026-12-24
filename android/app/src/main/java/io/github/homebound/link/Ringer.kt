package io.github.homebound.link

import android.annotation.SuppressLint
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.MediaPlayer
import android.media.RingtoneManager
import android.os.Handler
import android.os.Looper
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import io.github.homebound.R
import io.github.homebound.backup.Notifications
import io.github.homebound.util.Permissions

/** "Find my phone": rings at full alarm volume, also when the phone is silent, for at most a minute. */
object Ringer {
    private val main = Handler(Looper.getMainLooper())
    private var player: MediaPlayer? = null
    private var volumeBefore = -1
    private var timeout: Runnable? = null

    @SuppressLint("MissingPermission")
    fun start(ctx: Context) {
        if (player != null) return
        val app = ctx.applicationContext
        val audio = app.getSystemService(AudioManager::class.java)
        val sound = listOf(RingtoneManager.TYPE_ALARM, RingtoneManager.TYPE_RINGTONE, RingtoneManager.TYPE_NOTIFICATION)
            .firstNotNullOfOrNull { RingtoneManager.getDefaultUri(it) } ?: return
        player = runCatching {
            MediaPlayer().apply {
                setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ALARM)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION).build())
                setDataSource(app, sound)
                isLooping = true
                prepare()
                volumeBefore = audio.getStreamVolume(AudioManager.STREAM_ALARM)
                audio.setStreamVolume(AudioManager.STREAM_ALARM, audio.getStreamMaxVolume(AudioManager.STREAM_ALARM), 0)
                start()
            }
        }.getOrNull()
        val stop = PendingIntent.getService(app, 2, Intent(app, LinkService::class.java).setAction(LinkService.ACTION_STOP_RING),
            PendingIntent.FLAG_IMMUTABLE)
        if (Permissions.hasNotifications(app)) NotificationManagerCompat.from(app).notify(Notifications.ID_RING,
            NotificationCompat.Builder(app, Notifications.CHANNEL_RING).setSmallIcon(R.drawable.ic_notification)
                .setContentTitle("Here I am!").setContentText("Your PC is looking for this phone. Tap to stop the sound.")
                .setPriority(NotificationCompat.PRIORITY_MAX).setCategory(NotificationCompat.CATEGORY_ALARM)
                .setOngoing(true).setContentIntent(stop).addAction(0, "Found it", stop).build())
        timeout = Runnable { stop(app) }.also { main.postDelayed(it, 60_000) }
    }

    fun stop(ctx: Context) {
        timeout?.let(main::removeCallbacks)
        timeout = null
        NotificationManagerCompat.from(ctx).cancel(Notifications.ID_RING)
        val p = player ?: return
        player = null
        runCatching { p.stop(); p.release() }
        if (volumeBefore >= 0) ctx.getSystemService(AudioManager::class.java).setStreamVolume(AudioManager.STREAM_ALARM, volumeBefore, 0)
        volumeBefore = -1
    }
}
