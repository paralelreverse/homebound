package io.github.homebound.link

import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Settings
import io.github.homebound.net.Discovery
import io.github.homebound.net.ServerApi
import kotlinx.coroutines.flow.MutableStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** What the phone can share live with the PC. Each one can be switched off in the app. */
enum class LinkFeature(val key: String, val label: String, val about: String) {
    NOTIFICATIONS("notifications", "Notifications", "See and answer them on the PC"),
    MESSAGES("messages", "Text messages", "Read and write SMS on the PC"),
    CALLS("calls", "Calls", "See who is calling and silence the phone"),
    FILES("files", "Files", "Browse this phone's files on the PC"),
    MEDIA("media", "Music", "Control what is playing"),
    DEVICES("devices", "Connected devices", "Show headphones, watches and others connected to this phone on the PC"),
    CLIPBOARD("clipboard", "Clipboard", "Text copied on the PC can be sent here"),
    RING("ring", "Find my phone", "Let the PC make this phone ring"),
}

/**
 * The live connection to the PC (see docs/PROTOCOL.md, "Phone link"). [LinkService] holds it open; every
 * other part of the app only calls [send].
 */
object Link {
    enum class State { OFF, LOOKING, CONNECTED }

    val state = MutableStateFlow(State.OFF)
    @Volatile var api: ServerApi? = null
        private set
    private val outbox = LinkedBlockingQueue<JSONObject>(1000)

    val isConnected get() = state.value == State.CONNECTED

    fun event(type: String) = JSONObject().put("type", type)

    /** Queues news for the PC; dropped when it isn't connected (it gets the current state after connecting). */
    fun send(event: JSONObject) {
        if (isConnected) outbox.offer(event)
    }

    /** The user changed a switch or a permission: tell the PC. */
    fun changed(ctx: Context) {
        if (isConnected) ctx.startService(Intent(ctx, LinkService::class.java).setAction(LinkService.ACTION_ANNOUNCE))
    }

    fun connected(api: ServerApi) {
        outbox.clear()
        this.api = api
        state.value = State.CONNECTED
    }

    fun disconnected(next: State) {
        state.value = next
        api = null
    }

    /** Sends queued events until [active] is false. Runs on its own thread. */
    fun pump(api: ServerApi, active: () -> Boolean) {
        while (active()) {
            val first = outbox.poll(1, TimeUnit.SECONDS) ?: continue
            val batch = JSONArray().put(first)
            while (batch.length() < 50) batch.put(outbox.poll() ?: break)
            api.linkEvents(batch)
        }
    }

    // ------------------------------------------------------------- finding the PC
    private const val WORK_CHECK = "homebound-link-check"
    private const val WORK_PERIODIC = "homebound-link-periodic"
    @Volatile private var lastCheck = 0L

    /** Looks for the PC now (after joining Wi-Fi, opening the app, turning the screen on). */
    fun check(ctx: Context, delaySeconds: Long = 0) {
        if (!Settings(ctx).linkActive || state.value != State.OFF) return
        val now = System.currentTimeMillis()
        if (delaySeconds == 0L && now - lastCheck < 20_000) return
        lastCheck = now
        WorkManager.getInstance(ctx).enqueueUniqueWork(WORK_CHECK, ExistingWorkPolicy.REPLACE,
            OneTimeWorkRequestBuilder<LinkCheckWorker>().setInitialDelay(delaySeconds, TimeUnit.SECONDS).build())
    }

    /** Keeps looking every 15 minutes while on Wi-Fi, for a PC that is switched on later. */
    fun setup(ctx: Context) {
        val wm = WorkManager.getInstance(ctx)
        if (!Settings(ctx).linkActive) {
            wm.cancelUniqueWork(WORK_PERIODIC)
            wm.cancelUniqueWork(WORK_CHECK)
            ctx.stopService(Intent(ctx, LinkService::class.java))
            return
        }
        wm.enqueueUniquePeriodicWork(WORK_PERIODIC, ExistingPeriodicWorkPolicy.UPDATE,
            PeriodicWorkRequestBuilder<LinkCheckWorker>(15, TimeUnit.MINUTES)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.UNMETERED).build()).build())
    }

    /** The PC on this Wi-Fi, if its desktop app is running. Blocking. */
    fun find(ctx: Context): ServerApi? {
        val s = Settings(ctx)
        val network = Discovery.wifiNetwork(ctx) ?: return null
        val ep = Discovery.find(ctx, s, network) ?: return null
        s.lastHost = ep.host
        val api = ServerApi(ep.host, ep.port, s.fingerprint, "${s.deviceId}.${s.deviceKey}", network)
        return api.takeIf { runCatching { it.hello().optBoolean("link") }.getOrDefault(false) }
    }
}

/** Starts [LinkService] only when the PC is really there, so nothing is shown on other networks. */
class LinkCheckWorker(ctx: Context, params: WorkerParameters) : Worker(ctx, params) {
    override fun doWork(): Result {
        val ctx = applicationContext
        if (!Settings(ctx).linkActive || Link.state.value != Link.State.OFF) return Result.success()
        if (Link.find(ctx) == null) return Result.success()
        try {
            ContextCompat.startForegroundService(ctx, Intent(ctx, LinkService::class.java))
        } catch (e: Exception) {
            // Android 12+: not from the background unless the battery setting is "unrestricted"
            ActivityLog.add(ctx, "Can't connect to the PC in the background: allow “unrestricted battery”")
        }
        return Result.success()
    }
}
