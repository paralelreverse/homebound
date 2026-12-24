package io.github.homebound.link

import android.app.Activity
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Telephony
import android.telephony.SmsManager
import androidx.core.content.edit
import io.github.homebound.backup.Notifications
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.util.UUID

/**
 * Texts sent for the PC, until the mobile network answered for each of them. Android stores a text in the phone's
 * messages only when it was sent, and says why it failed only to the app that sent it, so both are kept here.
 */
object Outgoing {
    const val SENDING = "sending"
    const val SENT = "sent"
    const val FAILED = "failed"
    /** The network never answered: it may have arrived or not. */
    const val UNCONFIRMED = "unconfirmed"

    private const val KEEP_MS = 7 * 86_400_000L
    private const val ANSWER_MS = 10 * 60_000L

    class Message(val key: String, val number: String, val thread: Long, val text: String, val date: Long,
                  val open: Set<Int>, val state: String, val error: String) {
        fun json(): JSONObject = JSONObject().put("key", key).put("number", number).put("thread", thread).put("text", text)
            .put("date", date).put("open", JSONArray(open.toList())).put("state", state).put("error", error)

        /** What to tell the user now. */
        val shown get() = if (state == SENDING && System.currentTimeMillis() - date > ANSWER_MS) UNCONFIRMED else state
        val shownError get() = if (shown == UNCONFIRMED) "The mobile network gave no answer. Check on the phone." else error

        fun with(open: Set<Int>, state: String, error: String) = Message(key, number, thread, text, date, open, state, error)
    }

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("outgoing", Context.MODE_PRIVATE)

    private fun load(ctx: Context): List<Message> {
        val list = runCatching { JSONArray(prefs(ctx).getString("messages", "[]")) }.getOrElse { JSONArray() }
        return (0 until list.length()).map { list.getJSONObject(it) }.map { o ->
            val open = o.getJSONArray("open")
            Message(o.getString("key"), o.getString("number"), o.getLong("thread"), o.getString("text"), o.getLong("date"),
                (0 until open.length()).map { open.getInt(it) }.toSet(), o.getString("state"), o.getString("error"))
        }.filter { System.currentTimeMillis() - it.date < KEEP_MS }
    }

    private fun save(ctx: Context, list: List<Message>) =
        prefs(ctx).edit(commit = true) { putString("messages", JSONArray(list.map { it.json() }).toString()) }

    @Synchronized
    fun of(ctx: Context, thread: Long): List<Message> = load(ctx).filter { it.thread == thread }.sortedBy { it.date }

    /** Every text that wasn't sent, or not yet, oldest first. */
    @Synchronized
    fun unsent(ctx: Context): List<Message> = load(ctx).filter { it.state != SENT && it.thread >= 0 }.sortedBy { it.date }

    /**
     * Hands a text to Android. The result comes later, in [result]. [key] names this text: when the PC repeats a
     * request because the answer got lost, it isn't sent twice. Returns the conversation it belongs to.
     */
    @Suppress("DEPRECATION")
    fun send(ctx: Context, number: String, text: String, key: String): Long {
        if (number.isBlank() || text.isBlank()) throw IOException("Nothing to send.")
        val id = key.ifEmpty { UUID.randomUUID().toString() }
        val sms = if (Build.VERSION.SDK_INT >= 31) ctx.getSystemService(SmsManager::class.java) else SmsManager.getDefault()
        val parts = sms.divideMessage(text)
        val message = synchronized(this) {
            val list = load(ctx)
            list.firstOrNull { it.key == id && it.state != FAILED }?.let { return it.thread }
            val thread = runCatching { Telephony.Threads.getOrCreateThreadId(ctx, number) }.getOrDefault(-1L)
            Message(id, number, thread, text, System.currentTimeMillis(), parts.indices.toSet(), SENDING, "")
                .also { new -> save(ctx, list.filter { it.key != id } + new) }
        }
        val answers = ArrayList(parts.indices.map { part ->
            // The address makes every PendingIntent different.
            val intent = Intent(ctx, SmsSentReceiver::class.java).setData(Uri.parse("sent:${Uri.encode(id)}/$part"))
            PendingIntent.getBroadcast(ctx, 0, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        })
        try {
            if (parts.size > 1) sms.sendMultipartTextMessage(number, null, parts, answers, null)
            else sms.sendTextMessage(number, null, text, answers[0], null)
        } catch (e: Exception) {
            synchronized(this) { save(ctx, load(ctx).filter { it.key != id }) }
            throw e
        }
        return message.thread
    }

    /** The network's answer for one part of a text. Blocking: tells the PC, or the user here if that fails. */
    fun result(ctx: Context, key: String, part: Int, code: Int) {
        val now = synchronized(this) {
            val list = load(ctx)
            val m = list.firstOrNull { it.key == key } ?: return
            if (m.state != SENDING) return
            val open = m.open - part
            val new = when {
                code != Activity.RESULT_OK -> m.with(open, FAILED, reason(code))
                open.isEmpty() -> m.with(open, SENT, "")
                else -> m.with(open, SENDING, "")
            }
            save(ctx, list.map { if (it.key == key) new else it })
            new
        }
        if (now.state == SENDING) return
        val name = Texts.name(ctx, now.number)
        // Not through Link.send: a PC that just fell asleep still looks connected, and the news would be lost.
        val told = Link.api?.let { api ->
            val status = Link.event("sms.status").put("state", now.state).put("number", now.number).put("name", name)
                .put("text", now.text.take(200)).put("error", now.error)
            runCatching { api.linkTell(JSONArray().put(status).put(Link.event("sms.changed"))) }.isSuccess
        } ?: false
        if (!told && now.state == FAILED)
            Notifications(ctx).result("Your text to ${name.ifEmpty { now.number }} was not sent", now.error, Notifications.ID_TEXT)
    }

    private fun reason(code: Int) = when (code) {
        SmsManager.RESULT_ERROR_RADIO_OFF -> "The phone is in airplane mode."
        SmsManager.RESULT_ERROR_NO_SERVICE -> "The phone has no signal."
        SmsManager.RESULT_ERROR_LIMIT_EXCEEDED -> "Android stopped it: too many texts in a short time."
        SmsManager.RESULT_ERROR_SHORT_CODE_NOT_ALLOWED, SmsManager.RESULT_ERROR_SHORT_CODE_NEVER_ALLOWED ->
            "The phone doesn't allow texts to this paid number."
        SmsManager.RESULT_ERROR_GENERIC_FAILURE -> "The mobile network didn't accept it."
        else -> "The phone couldn't send it (error $code)."
    }
}

/** Android reports here whether a text was sent. Works without the connection to the PC, too. */
class SmsSentReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val parts = intent.data?.schemeSpecificPart ?: return
        val part = parts.substringAfterLast('/').toIntOrNull() ?: return
        val code = resultCode
        val pending = goAsync()
        Thread {
            try {
                Outgoing.result(context.applicationContext, parts.substringBeforeLast('/'), part, code)
            } finally {
                pending.finish()
            }
        }.start()
    }
}
