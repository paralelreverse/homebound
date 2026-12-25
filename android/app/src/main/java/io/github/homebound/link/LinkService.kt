package io.github.homebound.link

import android.Manifest
import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.database.ContentObserver
import android.media.AudioManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.Uri
import android.os.BatteryManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.telephony.TelephonyManager
import android.util.Base64
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import io.github.homebound.MainActivity
import io.github.homebound.R
import io.github.homebound.backup.Notifications
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Settings
import io.github.homebound.net.ServerApi
import io.github.homebound.util.Permissions
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.Executors
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit

/**
 * Holds the connection to the PC while the phone is at home, and does what the PC asks. It ends by itself
 * when the PC has been unreachable for two minutes; [LinkCheckWorker] starts it again later.
 */
class LinkService : Service() {
    companion object {
        private const val TAG = "Homebound"
        const val ACTION_STOP_RING = "io.github.homebound.STOP_RING"
        const val ACTION_ANNOUNCE = "io.github.homebound.ANNOUNCE"
        private const val GIVE_UP_MS = 120_000L
    }

    private lateinit var settings: Settings
    private val main = Handler(Looper.getMainLooper())
    private val jobs = Executors.newFixedThreadPool(4)
    private val nudge = Semaphore(0)
    @Volatile private var stopping = false
    private var worker: Thread? = null
    private var battery: Pair<Int, Boolean>? = null
    private var callState = TelephonyManager.EXTRA_STATE_IDLE
    private var callNumber = ""
    private var ringMuted = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        settings = Settings(this)
        try {
            ServiceCompat.startForeground(this, Notifications.ID_LINK, status(false),
                if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE else 0)
        } catch (e: Exception) {
            Log.w(TAG, "Phone link can't run in the background", e)
            stopping = true
            stopSelf()
            return
        }
        Link.state.value = Link.State.LOOKING
        registerEverything()
        worker = Thread(::loop, "homebound-link").apply { start() }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP_RING -> Ringer.stop(this)
            ACTION_ANNOUNCE -> if (Link.isConnected) announce()
        }
        return if (stopping) START_NOT_STICKY else START_STICKY
    }

    override fun onDestroy() {
        stopping = true
        nudge.release()
        worker?.interrupt()
        Link.api?.closeLink()
        runCatching { unregisterReceiver(receiver) }
        runCatching { contentResolver.unregisterContentObserver(smsObserver) }
        runCatching { getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(wifi) }
        Ringer.stop(this)
        muteRinger(false)
        main.removeCallbacksAndMessages(null)
        jobs.shutdownNow()
        Link.disconnected(Link.State.OFF)
        super.onDestroy()
    }

    private fun status(connected: Boolean): Notification {
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), PendingIntent.FLAG_IMMUTABLE)
        val b = NotificationCompat.Builder(this, Notifications.CHANNEL_LINK)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(if (connected) "Connected to ${settings.serverName}" else "Looking for ${settings.serverName}…")
            .setOngoing(true).setSilent(true).setShowWhen(false).setContentIntent(open)
        if (connected) b.addAction(0, "Send clipboard", PendingIntent.getActivity(this, 1,
            Intent(this, ClipboardActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK), PendingIntent.FLAG_IMMUTABLE))
        return b.build()
    }

    // ------------------------------------------------------------------ connection
    private fun loop() {
        var lostAt = System.currentTimeMillis()
        while (!stopping) {
            val api = runCatching { Link.find(this) }.getOrNull()
            if (api != null && !stopping) {
                try {
                    session(api)
                } catch (e: Exception) {
                    Log.i(TAG, "Phone link ended: ${e.message}")
                }
                Link.disconnected(if (stopping) Link.State.OFF else Link.State.LOOKING)
                if (!stopping) runCatching { ServiceCompat.startForeground(this, Notifications.ID_LINK, status(false),
                    if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE else 0) }
                lostAt = System.currentTimeMillis()
            }
            if (stopping) break
            if (System.currentTimeMillis() - lostAt > GIVE_UP_MS) {
                main.post { stopSelf() }
                return
            }
            // The Wi-Fi callback cuts the wait short.
            runCatching { nudge.tryAcquire(if (api != null) 3 else 12, TimeUnit.SECONDS); nudge.drainPermits() }
        }
    }

    private fun session(api: ServerApi) {
        api.openLink().use { stream ->
            val lines = stream.body?.source() ?: throw IOException("no stream")
            Link.connected(api)
            ServiceCompat.startForeground(this, Notifications.ID_LINK, status(true),
                if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE else 0)
            ActivityLog.add(this, "Phone link connected to ${settings.serverName}")
            var alive = true
            val sender = Thread({
                try {
                    Link.pump(api) { alive && !stopping }
                } catch (e: Exception) {
                    api.closeLink()  // makes the reader below stop as well
                }
            }, "homebound-link-send").apply { start() }
            try {
                announce()
                while (!stopping) {
                    val line = lines.readUtf8Line() ?: break
                    val msg = runCatching { JSONObject(line) }.getOrNull() ?: continue
                    if (msg.optString("type") !in setOf("ping", "welcome")) jobs.execute { handle(api, msg) }
                }
            } finally {
                alive = false
                sender.interrupt()
            }
        }
    }

    /** Everything the PC should know right after connecting. */
    private fun announce() {
        Link.send(info())
        battery?.let { sendBattery(it) }
        sendDevices()
        NotificationMirror.instance?.sendAll()
    }

    private fun info(): JSONObject {
        val features = JSONObject()
        for (f in LinkFeature.entries) features.put(f.key, when {
            !settings.linkEnabled(f) -> "off"
            LinkPermissions.missing(this, f).isNotEmpty() -> "permission"
            else -> true
        })
        return Link.event("info").put("features", features).put("model", "${Build.MANUFACTURER} ${Build.MODEL}")
    }

    // -------------------------------------------------------------- what the PC asks
    private fun need(f: LinkFeature) {
        if (!settings.linkEnabled(f)) throw IOException("“${f.label}” is switched off in the app on the phone.")
        if (LinkPermissions.missing(this, f).isNotEmpty())
            throw IOException("Open the app on the phone and allow “${f.label}” first.")
    }

    private fun handle(api: ServerApi, m: JSONObject) {
        val id = m.optString("id")
        val answer = try {
            act(api, m)
        } catch (e: Exception) {
            Log.w(TAG, "Phone link: ${m.optString("type")} failed", e)
            JSONObject().put("error", e.message ?: "This didn't work on the phone.")
        }
        if (id.isNotEmpty()) Link.send((answer ?: JSONObject()).put("type", "reply").put("to", id))
    }

    private fun act(api: ServerApi, m: JSONObject): JSONObject? {
        when (val type = m.getString("type")) {
            "ring" -> {
                if (m.optBoolean("on", true)) { need(LinkFeature.RING); main.post { Ringer.start(this) } }
                else main.post { Ringer.stop(this) }
            }
            "clipboard" -> { need(LinkFeature.CLIPBOARD); main.post { Clipboard.set(this, m.getString("text")) } }
            "call.silence" -> { need(LinkFeature.CALLS); muteRinger(true) }
            "file" -> Files.receive(this, api, m)
            "files.list" -> { need(LinkFeature.FILES); return Files.list(this, m.optString("path")) }
            "files.get" -> {
                need(LinkFeature.FILES)
                val f = Files.resolve(this, m.getString("path"))
                if (!f.isFile || !f.canRead()) throw IOException("This file can't be read.")
                f.inputStream().use { api.linkUpload(m.getString("transfer"), it, f.length()) }
            }
            "contacts" -> { need(LinkFeature.MESSAGES); return Texts.contacts(this) }
            "sms.threads" -> { need(LinkFeature.MESSAGES); return Texts.threads(this) }
            "sms.messages" -> { need(LinkFeature.MESSAGES)
                return Texts.messages(this, m.getLong("thread"), m.optLong("before", Long.MAX_VALUE), m.optBoolean("pictures")) }
            "sms.picture" -> { need(LinkFeature.MESSAGES)
                val picture = Texts.picture(this, m.getString("picture"))
                if (m.has("transfer")) picture.inputStream().use { api.linkUpload(m.getString("transfer"), it, picture.size.toLong()) }
                else return JSONObject().put("jpeg", Base64.encodeToString(
                    Pictures.jpeg(Pictures.decode(picture, m.optInt("size", 480).coerceIn(64, 1600)), 80), Base64.NO_WRAP))
            }
            // Not a field of "sms.send": an older app would send the text without the picture.
            "mms.send" -> { need(LinkFeature.MESSAGES)
                return JSONObject().put("thread", Outgoing.sendPicture(this, m.getString("number"), m.optString("text"), m.getString("key")) {
                    api.linkDownload(m.getString("transfer"), it) }) }
            "sms.send" -> { need(LinkFeature.MESSAGES)
                return JSONObject().put("thread", Outgoing.send(this, m.getString("number"), m.getString("text"), m.optString("key"))) }
            "media" -> { need(LinkFeature.MEDIA); NotificationMirror.instance?.media(m.getString("player"), m.getString("command")) }
            "notification.dismiss" -> { need(LinkFeature.NOTIFICATIONS); NotificationMirror.instance?.dismiss(m.getString("key")) }
            "notification.action" -> { need(LinkFeature.NOTIFICATIONS)
                NotificationMirror.instance?.action(m.getString("key"), m.getInt("index")) }
            "notification.reply" -> { need(LinkFeature.NOTIFICATIONS)
                NotificationMirror.instance?.reply(m.getString("key"), m.getString("text")) }
            else -> throw IOException("This version of the phone app can't do that yet ($type).")
        }
        return null
    }

    // --------------------------------------------------------------- what we report
    private fun registerEverything() {
        ContextCompat.registerReceiver(this, receiver, IntentFilter().apply {
            addAction(Intent.ACTION_BATTERY_CHANGED)
            addAction(TelephonyManager.ACTION_PHONE_STATE_CHANGED)
            addAction(BluetoothDevice.ACTION_ACL_CONNECTED)
            addAction(BluetoothDevice.ACTION_ACL_DISCONNECTED)
            addAction(BluetoothAdapter.ACTION_STATE_CHANGED)
            addAction(Bluetooth.BATTERY_CHANGED)
        }, ContextCompat.RECEIVER_EXPORTED)  // all are sent by the system only
        // Without the permission this fails; info() then tells the PC why there are no messages.
        runCatching { contentResolver.registerContentObserver(Uri.parse("content://mms-sms/"), true, smsObserver) }
        val request = NetworkRequest.Builder().addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET).build()
        runCatching { getSystemService(ConnectivityManager::class.java).registerNetworkCallback(request, wifi) }
    }

    private val wifi = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) = nudge.release()
        override fun onLost(network: Network) { Link.api?.closeLink() }
    }

    private val smsObserver = object : ContentObserver(main) {
        private val tell = Runnable { Link.send(Link.event("sms.changed")) }
        override fun onChange(selfChange: Boolean) {
            if (!settings.linkEnabled(LinkFeature.MESSAGES)) return
            main.removeCallbacks(tell)
            main.postDelayed(tell, 700)  // one message causes several changes
        }
    }

    private val receiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.action) {
                Intent.ACTION_BATTERY_CHANGED -> {
                    val level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, 0) * 100 /
                        intent.getIntExtra(BatteryManager.EXTRA_SCALE, 100).coerceAtLeast(1)
                    val now = level to (intent.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) != 0)
                    if (now != battery) { battery = now; sendBattery(now) }
                }
                TelephonyManager.ACTION_PHONE_STATE_CHANGED -> {
                    @Suppress("DEPRECATION")
                    intent.getStringExtra(TelephonyManager.EXTRA_INCOMING_NUMBER)?.let { callNumber = it }
                    val state = intent.getStringExtra(TelephonyManager.EXTRA_STATE) ?: return
                    // Android sends this twice, the second time with the number.
                    main.removeCallbacksAndMessages(callToken)
                    main.postDelayed({ onCall(state) }, callToken, 300)
                }
                BluetoothDevice.ACTION_ACL_CONNECTED, BluetoothDevice.ACTION_ACL_DISCONNECTED,
                BluetoothAdapter.ACTION_STATE_CHANGED, Bluetooth.BATTERY_CHANGED -> {
                    // Headphones report in several steps; name and battery come a moment later.
                    main.removeCallbacksAndMessages(devicesToken)
                    main.postDelayed({ sendDevices() }, devicesToken, 1500)
                }
            }
        }
    }
    private val callToken = Any()
    private val devicesToken = Any()

    private fun sendDevices() {
        if (!Link.isConnected || jobs.isShutdown) return
        jobs.execute {
            val list = if (settings.linkEnabled(LinkFeature.DEVICES)) Bluetooth.connected(this) else JSONArray()
            Link.send(Link.event("devices").put("items", list))
        }
    }

    private fun sendBattery(b: Pair<Int, Boolean>) =
        Link.send(Link.event("battery").put("level", b.first).put("charging", b.second))

    private fun onCall(state: String) {
        if (state == callState) return
        val before = callState
        callState = state
        if (state == TelephonyManager.EXTRA_STATE_IDLE) muteRinger(false)
        if (!settings.linkEnabled(LinkFeature.CALLS)) return
        val number = callNumber
        if (state == TelephonyManager.EXTRA_STATE_IDLE) callNumber = ""
        jobs.execute {
            Link.send(Link.event("call").put("state", when (state) {
                TelephonyManager.EXTRA_STATE_RINGING -> "ringing"
                TelephonyManager.EXTRA_STATE_OFFHOOK -> "talking"
                else -> "idle"
            }).put("number", number).put("name", Texts.name(this, number))
                .put("missed", before == TelephonyManager.EXTRA_STATE_RINGING && state == TelephonyManager.EXTRA_STATE_IDLE))
        }
    }

    @Suppress("DEPRECATION", "MissingPermission")
    private fun ringing() = getSystemService(TelephonyManager::class.java).callState == TelephonyManager.CALL_STATE_RINGING

    /** Never leave the phone silent because the end of the call was missed. */
    private val unmuteCheck = object : Runnable {
        override fun run() {
            if (runCatching { ringing() }.getOrDefault(false)) main.postDelayed(this, 5_000) else muteRinger(false)
        }
    }

    /** Silences the ringtone of the current call only. */
    @Synchronized
    private fun muteRinger(mute: Boolean) {
        if (mute == ringMuted) return
        if (mute && !ringing()) throw IOException("The phone is not ringing.")
        main.removeCallbacks(unmuteCheck)
        if (mute) main.postDelayed(unmuteCheck, 5_000)
        try {
            getSystemService(AudioManager::class.java).adjustStreamVolume(AudioManager.STREAM_RING,
                if (mute) AudioManager.ADJUST_MUTE else AudioManager.ADJUST_UNMUTE, 0)
            ringMuted = mute
        } catch (e: SecurityException) {
            if (mute) throw IOException("The phone is in “Do not disturb” and doesn't allow this.")
        }
    }
}

/** Android permissions each feature needs. */
object LinkPermissions {
    fun runtime(f: LinkFeature): List<String> = when (f) {
        LinkFeature.MESSAGES -> listOf(Manifest.permission.READ_SMS, Manifest.permission.SEND_SMS, Manifest.permission.READ_CONTACTS)
        LinkFeature.CALLS -> listOf(Manifest.permission.READ_PHONE_STATE, Manifest.permission.READ_CALL_LOG, Manifest.permission.READ_CONTACTS)
        LinkFeature.DEVICES -> Bluetooth.permissions()
        else -> emptyList()
    }

    /** What is still missing: permission names, "listener" (notification access) or "storage" (all files). */
    fun missing(ctx: Context, f: LinkFeature): List<String> = when (f) {
        LinkFeature.NOTIFICATIONS, LinkFeature.MEDIA -> if (NotificationMirror.allowed(ctx)) emptyList() else listOf("listener")
        LinkFeature.FILES -> if (Permissions.hasStorage(ctx)) emptyList() else listOf("storage")
        else -> runtime(f).filter { !Permissions.granted(ctx, it) }
    }
}
