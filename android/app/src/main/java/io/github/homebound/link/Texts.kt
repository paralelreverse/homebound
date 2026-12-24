package io.github.homebound.link

import android.content.Context
import android.net.Uri
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.provider.ContactsContract.PhoneLookup
import android.provider.Telephony.Mms
import android.provider.Telephony.Sms
import org.json.JSONArray
import org.json.JSONObject
import kotlin.math.abs

/** Text messages and contact names for the PC. */
object Texts {
    private const val PAGE = 60

    fun name(ctx: Context, number: String): String {
        if (number.isBlank()) return ""
        return runCatching {
            ctx.contentResolver.query(Uri.withAppendedPath(PhoneLookup.CONTENT_FILTER_URI, Uri.encode(number)),
                arrayOf(PhoneLookup.DISPLAY_NAME), null, null, null)?.use { if (it.moveToFirst()) it.getString(0) else null }
        }.getOrNull().orEmpty()
    }

    /** Names and numbers, for starting a new conversation. */
    fun contacts(ctx: Context): JSONObject {
        val out = JSONArray()
        val seen = HashSet<String>()
        ctx.contentResolver.query(Phone.CONTENT_URI, arrayOf(Phone.DISPLAY_NAME, Phone.NUMBER), null, null,
            "${Phone.DISPLAY_NAME} COLLATE NOCASE ASC")?.use { c ->
            while (c.moveToNext() && out.length() < 5000) {
                val number = c.getString(1) ?: continue
                if (seen.add(c.getString(0) + number.filter { it.isDigit() || it == '+' }))
                    out.put(JSONObject().put("name", c.getString(0) ?: number).put("number", number))
            }
        }
        return JSONObject().put("contacts", out)
    }

    /** The newest conversations. Works from the message tables: the "threads" view differs between makers. */
    fun threads(ctx: Context): JSONObject {
        class T(val date: Long, val text: String, val address: String, val state: String, var unread: Int)
        val threads = LinkedHashMap<Long, T>()
        ctx.contentResolver.query(Sms.CONTENT_URI, arrayOf(Sms.THREAD_ID, Sms.DATE, Sms.BODY, Sms.ADDRESS, Sms.TYPE, Sms.READ),
            "${Sms.TYPE}<>${Sms.MESSAGE_TYPE_DRAFT}", null, "${Sms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && (threads.size < 100 || c.position < 3000)) {
                val t = threads.getOrPut(c.getLong(0)) {
                    if (threads.size >= 100) return@use
                    T(c.getLong(1), c.getString(2).orEmpty(), c.getString(3).orEmpty(), smsState(c.getInt(4)), 0)
                }
                if (c.getInt(5) == 0 && c.getInt(4) == Sms.MESSAGE_TYPE_INBOX) t.unread++
            }
        }
        ctx.contentResolver.query(Mms.CONTENT_URI, arrayOf(Mms.THREAD_ID, Mms.DATE, Mms._ID, Mms.MESSAGE_BOX),
            "${Mms.MESSAGE_BOX}<>${Mms.MESSAGE_BOX_DRAFTS}", null, "${Mms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < 300) {
                val thread = c.getLong(0)
                val date = c.getLong(1) * 1000
                val old = threads[thread]
                if (old != null && old.date >= date) continue
                val id = c.getLong(2)
                threads[thread] = T(date, mmsText(ctx, id), old?.address?.ifEmpty { null } ?: mmsAddress(ctx, id),
                    mmsState(c.getInt(3)), old?.unread ?: 0)
            }
        }
        // Android doesn't store a text that failed; without this, a new conversation could be missing here.
        for (o in Outgoing.unsent(ctx)) {
            val old = threads[o.thread]
            if (old == null || old.date < o.date)
                threads[o.thread] = T(o.date, o.text, old?.address?.ifEmpty { null } ?: o.number, o.shown, old?.unread ?: 0)
        }
        val names = HashMap<String, String>()
        return JSONObject().put("threads", JSONArray(threads.entries.sortedByDescending { it.value.date }.take(100).map { (id, t) ->
            JSONObject().put("id", id).put("number", t.address).put("date", t.date).put("text", t.text.take(200))
                .put("name", names.getOrPut(t.address) { name(ctx, t.address) }).put("sent", t.state.isNotEmpty()).put("state", t.state).put("unread", t.unread)
        }))
    }

    /** Empty for a received message. */
    private fun smsState(type: Int) = when (type) {
        Sms.MESSAGE_TYPE_INBOX -> ""
        Sms.MESSAGE_TYPE_FAILED -> Outgoing.FAILED
        Sms.MESSAGE_TYPE_OUTBOX, Sms.MESSAGE_TYPE_QUEUED -> Outgoing.SENDING
        else -> Outgoing.SENT
    }

    private fun mmsState(box: Int) = when (box) {
        Mms.MESSAGE_BOX_INBOX -> ""
        Mms.MESSAGE_BOX_FAILED -> Outgoing.FAILED
        Mms.MESSAGE_BOX_OUTBOX -> Outgoing.SENDING
        else -> Outgoing.SENT
    }

    private fun JSONObject.putState(state: String, error: String = "") =
        put("sent", state.isNotEmpty()).put("state", state).put("failed", state == Outgoing.FAILED).put("error", error)

    /** One page of a conversation, oldest first; [before] is the date of the oldest message already shown. */
    fun messages(ctx: Context, thread: Long, before: Long): JSONObject {
        val list = ArrayList<JSONObject>()
        ctx.contentResolver.query(Sms.CONTENT_URI, arrayOf(Sms.DATE, Sms.BODY, Sms.TYPE), "${Sms.THREAD_ID}=? AND ${Sms.DATE}<? AND ${Sms.TYPE}<>${Sms.MESSAGE_TYPE_DRAFT}",
            arrayOf("$thread", "$before"), "${Sms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < PAGE) list += JSONObject().put("date", c.getLong(0))
                .put("text", c.getString(1).orEmpty()).putState(smsState(c.getInt(2)))
        }
        // Texts sent for the PC: add the ones Android hasn't stored yet, and why others failed.
        val oldest = if (list.size >= PAGE) list.last().getLong("date") else 0
        val mine = list.filter { it.getBoolean("sent") }.toMutableList()
        for (o in Outgoing.of(ctx, thread)) {
            // The same words may be there twice: failed, and sent on the second try.
            val stored = mine.filter { it.getString("text") == o.text && it.getBoolean("failed") == (o.state == Outgoing.FAILED) }
                .minByOrNull { abs(it.getLong("date") - o.date) }?.takeIf { abs(it.getLong("date") - o.date) < 60_000 }
            if (stored != null) {
                mine -= stored
                if (o.shown == Outgoing.FAILED) stored.putState(o.shown, o.shownError)
            } else if (o.state != Outgoing.SENT && before == Long.MAX_VALUE && o.date >= oldest) {
                list += JSONObject().put("date", o.date).put("text", o.text).putState(o.shown, o.shownError)
            }
        }
        ctx.contentResolver.query(Mms.CONTENT_URI, arrayOf(Mms.DATE, Mms._ID, Mms.MESSAGE_BOX), "${Mms.THREAD_ID}=? AND ${Mms.DATE}<? AND ${Mms.MESSAGE_BOX}<>${Mms.MESSAGE_BOX_DRAFTS}",
            arrayOf("$thread", "${before / 1000}"), "${Mms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < PAGE) list += JSONObject().put("date", c.getLong(0) * 1000)
                .put("text", mmsText(ctx, c.getLong(1))).putState(mmsState(c.getInt(2))).put("mms", true)
        }
        list.sortByDescending { it.getLong("date") }
        return JSONObject().put("messages", JSONArray(list.take(PAGE).reversed())).put("more", list.size >= PAGE)
    }

    private fun mmsText(ctx: Context, id: Long): String {
        val texts = ArrayList<String>()
        var media = 0
        ctx.contentResolver.query(Uri.parse("content://mms/$id/part"), arrayOf("ct", "text"), null, null, null)?.use { c ->
            while (c.moveToNext()) when (c.getString(0)) {
                "text/plain" -> c.getString(1)?.let { texts += it }
                "application/smil" -> {}
                else -> media++
            }
        }
        if (media > 0) texts += if (media == 1) "[Attachment: see the phone]" else "[$media attachments: see the phone]"
        return texts.joinToString("\n")
    }

    private fun mmsAddress(ctx: Context, id: Long): String =
        ctx.contentResolver.query(Uri.parse("content://mms/$id/addr"), arrayOf("address", "type"), null, null, null)?.use { c ->
            var found = ""
            // 137 = from, 151 = to
            while (c.moveToNext()) {
                val a = c.getString(0).orEmpty()
                if (a.isNotEmpty() && a != "insert-address-token" && (found.isEmpty() || c.getInt(1) == 137)) found = a
            }
            found
        }.orEmpty()
}
