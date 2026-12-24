package io.github.homebound.link

import android.app.Notification
import android.app.RemoteInput
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Bitmap
import android.media.MediaMetadata
import android.media.session.MediaController
import android.media.session.MediaSessionManager
import android.media.session.PlaybackState
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import android.util.Base64
import androidx.core.app.NotificationManagerCompat
import androidx.core.graphics.drawable.toBitmap
import io.github.homebound.data.Settings
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.util.concurrent.ConcurrentHashMap

/** Shows this phone's notifications and music on the PC. Runs once the user allowed notification access. */
class NotificationMirror : NotificationListenerService() {
    companion object {
        @Volatile var instance: NotificationMirror? = null
            private set

        fun allowed(ctx: Context) = ctx.packageName in NotificationManagerCompat.getEnabledListenerPackages(ctx)

        private val QUIET_CATEGORIES = setOf(Notification.CATEGORY_TRANSPORT, Notification.CATEGORY_SERVICE,
            Notification.CATEGORY_PROGRESS, Notification.CATEGORY_CALL)
    }

    private val main = Handler(Looper.getMainLooper())
    private val iconsSent = ConcurrentHashMap.newKeySet<String>()
    private val controllers = LinkedHashMap<MediaController, MediaController.Callback>()

    private fun on(f: LinkFeature) = Link.isConnected && Settings(this).linkEnabled(f)

    override fun onListenerConnected() {
        instance = this
        registerReceiver(screen, IntentFilter(Intent.ACTION_SCREEN_ON))
        runCatching {
            val msm = getSystemService(MediaSessionManager::class.java)
            val me = ComponentName(this, NotificationMirror::class.java)
            msm.addOnActiveSessionsChangedListener(sessions, me, main)
            watch(msm.getActiveSessions(me))
        }
        if (Link.isConnected) sendAll()
        Link.check(this)
    }

    override fun onListenerDisconnected() {
        instance = null
        runCatching { unregisterReceiver(screen) }
        runCatching { getSystemService(MediaSessionManager::class.java).removeOnActiveSessionsChangedListener(sessions) }
        watch(emptyList())
    }

    /** Someone picks up the phone at home: a good moment to look for the PC. */
    private val screen = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) = Link.check(context)
    }

    // --------------------------------------------------------------- notifications
    private fun shown(sbn: StatusBarNotification): Boolean {
        val n = sbn.notification
        return sbn.packageName != packageName && !sbn.isOngoing && n.category !in QUIET_CATEGORIES &&
            n.flags and (Notification.FLAG_GROUP_SUMMARY or Notification.FLAG_LOCAL_ONLY) == 0
    }

    private fun Bundle.text(key: String) = getCharSequence(key)?.toString()?.trim().orEmpty()

    private fun replyAction(n: Notification) = n.actions.orEmpty().firstOrNull { a ->
        a.remoteInputs.orEmpty().any { it.allowFreeFormInput }
    }

    /** Buttons without a text field, in the order the PC gets them. */
    private fun plainActions(n: Notification) = n.actions.orEmpty().filter { it.remoteInputs.isNullOrEmpty() && !it.title.isNullOrBlank() }

    private fun json(sbn: StatusBarNotification): JSONObject? {
        if (!shown(sbn)) return null
        val n = sbn.notification
        val title = n.extras.text(Notification.EXTRA_CONVERSATION_TITLE).ifEmpty { n.extras.text(Notification.EXTRA_TITLE) }
        val text = n.extras.text(Notification.EXTRA_BIG_TEXT).ifEmpty { n.extras.text(Notification.EXTRA_TEXT) }
        if (title.isEmpty() && text.isEmpty()) return null
        val ranking = Ranking()
        val silent = currentRanking?.getRanking(sbn.key, ranking) == true &&
            ranking.importance < android.app.NotificationManager.IMPORTANCE_DEFAULT
        return Link.event("notification")
            .put("key", sbn.key).put("package", sbn.packageName).put("app", appName(sbn.packageName))
            .put("title", title).put("text", text).put("time", sbn.postTime).put("silent", silent)
            .put("dismissable", sbn.isClearable)
            .put("reply", replyAction(n)?.title?.toString() ?: "")
            .put("actions", JSONArray(plainActions(n).map { it.title.toString() }))
    }

    private fun appName(pkg: String): String = runCatching {
        packageManager.getApplicationLabel(packageManager.getApplicationInfo(pkg, 0)).toString()
    }.getOrDefault(pkg)

    private fun sendIcon(pkg: String) {
        if (!iconsSent.add(pkg)) return
        runCatching {
            val out = ByteArrayOutputStream()
            packageManager.getApplicationIcon(pkg).toBitmap(64, 64).compress(Bitmap.CompressFormat.PNG, 100, out)
            Link.send(Link.event("icon").put("package", pkg).put("png", Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP)))
        }
    }

    private fun active(): List<StatusBarNotification> = runCatching { activeNotifications?.toList() }.getOrNull().orEmpty()

    /** The current state, right after connecting. */
    fun sendAll() {
        iconsSent.clear()
        if (on(LinkFeature.NOTIFICATIONS)) {
            val items = active().sortedBy { it.postTime }.mapNotNull { sbn -> json(sbn)?.also { sendIcon(sbn.packageName) } }
            Link.send(Link.event("notifications").put("items", JSONArray(items)))
        }
        main.post(::sendMedia)
    }

    override fun onNotificationPosted(sbn: StatusBarNotification) {
        if (!on(LinkFeature.NOTIFICATIONS)) return
        json(sbn)?.let { sendIcon(sbn.packageName); Link.send(it) }
    }

    override fun onNotificationRemoved(sbn: StatusBarNotification) {
        if (on(LinkFeature.NOTIFICATIONS)) Link.send(Link.event("notification.removed").put("key", sbn.key))
    }

    private fun find(key: String) = active().firstOrNull { it.key == key }
        ?: throw IOException("This notification is no longer on the phone.")

    fun dismiss(key: String) = cancelNotification(key)

    fun action(key: String, index: Int) {
        val a = plainActions(find(key).notification).getOrNull(index) ?: throw IOException("This button no longer exists.")
        a.actionIntent.send()
    }

    fun reply(key: String, text: String) {
        val a = replyAction(find(key).notification) ?: throw IOException("This notification can't be answered anymore.")
        val intent = Intent()
        RemoteInput.addResultsToIntent(a.remoteInputs, intent, Bundle().apply {
            for (input in a.remoteInputs) putCharSequence(input.resultKey, text)
        })
        a.actionIntent.send(this, 0, intent)
    }

    // --------------------------------------------------------------------- music
    private val sessions = MediaSessionManager.OnActiveSessionsChangedListener { watch(it.orEmpty()); mediaChanged() }
    private val tellMedia = Runnable { sendMedia() }

    private fun mediaChanged() {
        main.removeCallbacks(tellMedia)
        main.postDelayed(tellMedia, 200)
    }

    private fun watch(list: List<MediaController>) {
        controllers.forEach { (c, cb) -> c.unregisterCallback(cb) }
        controllers.clear()
        for (c in list) {
            val cb = object : MediaController.Callback() {
                override fun onPlaybackStateChanged(state: PlaybackState?) = mediaChanged()
                override fun onMetadataChanged(metadata: MediaMetadata?) = mediaChanged()
            }
            c.registerCallback(cb, main)
            controllers[c] = cb
        }
    }

    private fun sendMedia() {
        if (!on(LinkFeature.MEDIA)) return
        val players = JSONArray()
        for (c in controllers.keys) {
            val title = c.metadata?.getString(MediaMetadata.METADATA_KEY_TITLE).orEmpty()
            if (title.isEmpty()) continue
            players.put(JSONObject().put("id", c.packageName).put("app", appName(c.packageName)).put("title", title)
                .put("artist", c.metadata?.getString(MediaMetadata.METADATA_KEY_ARTIST).orEmpty())
                .put("playing", c.playbackState?.state == PlaybackState.STATE_PLAYING))
        }
        Link.send(Link.event("media").put("players", players))
    }

    fun media(player: String, command: String) = main.post {
        val t = controllers.keys.firstOrNull { it.packageName == player }?.transportControls ?: return@post
        when (command) {
            "play" -> t.play()
            "pause" -> t.pause()
            "next" -> t.skipToNext()
            "previous" -> t.skipToPrevious()
        }
    }
}
