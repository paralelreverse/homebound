package io.github.homebound.link

import android.content.Context
import android.net.Uri
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.provider.ContactsContract.PhoneLookup
import android.provider.Telephony.Mms
import android.provider.Telephony.Sms
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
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

    /** Who takes part in the conversations (all, or one), without the user. Empty where a maker changed these tables. */
    private fun people(ctx: Context, thread: Long? = null): Map<Long, List<String>> = runCatching {
        val address = HashMap<String, String>()
        ctx.contentResolver.query(Uri.parse("content://mms-sms/canonical-addresses"), null, null, null, null)?.use { c ->
            val id = c.getColumnIndexOrThrow("_id")
            val value = c.getColumnIndexOrThrow("address")
            while (c.moveToNext()) address[c.getString(id)] = c.getString(value).orEmpty()
        }
        val out = HashMap<Long, List<String>>()
        ctx.contentResolver.query(Uri.parse("content://mms-sms/conversations?simple=true"), arrayOf("_id", "recipient_ids"),
            thread?.let { "_id=$it" }, null, null)?.use { c ->
            while (c.moveToNext()) {
                val ids = c.getString(1).orEmpty().split(' ').filter { it.isNotEmpty() }
                val list = ids.mapNotNull { address[it] }.filter { it.isNotEmpty() }
                if (list.isNotEmpty() && list.size == ids.size) out[c.getLong(0)] = list
            }
        }
        out
    }.getOrDefault(emptyMap())

    /** For threads that [people] doesn't know: a picture or group message to several people. A received one also lists the user's own number. */
    private fun groupOf(ctx: Context, mms: Long, sent: Boolean): List<String>? {
        val (from, to) = mmsPeople(ctx, mms)
        return if (to.size > 1) (listOf(if (sent) "" else from) + to).filter { it.isNotEmpty() }.distinct() else null
    }

    /** The newest conversations. Works from the message tables: the "threads" view differs between makers. */
    fun threads(ctx: Context): JSONObject {
        class T(val date: Long, val text: String, val address: String, val state: String, var unread: Int)
        val threads = LinkedHashMap<Long, T>()
        val members = HashMap(people(ctx))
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
                val id = c.getLong(2)
                val sent = c.getInt(3) != Mms.MESSAGE_BOX_INBOX
                if (thread !in members) members[thread] = groupOf(ctx, id, sent).orEmpty()
                if (old != null && old.date >= date) continue
                threads[thread] = T(date, content(ctx, id).let { (text, pictures) -> if (pictures.isEmpty()) text else withPicture(text, pictures.size) }, old?.address?.ifEmpty { null } ?: mmsAddress(ctx, id, sent),
                    mmsState(c.getInt(3)), old?.unread ?: 0)
            }
        }
        // Android doesn't store a text that failed; without this, a new conversation could be missing here.
        for (o in Outgoing.unsent(ctx)) {
            val old = threads[o.thread]
            if (old == null || old.date < o.date)
                threads[o.thread] = T(o.date, o.preview, old?.address?.ifEmpty { null } ?: o.number, o.shown, old?.unread ?: 0)
        }
        val names = HashMap<String, String>()
        return JSONObject().put("threads", JSONArray(threads.entries.sortedByDescending { it.value.date }.take(100).map { (id, t) ->
            fun nameOf(number: String) = names.getOrPut(number) { name(ctx, number) }
            val all = members[id].orEmpty()
            val o = JSONObject().put("id", id).put("date", t.date).put("text", t.text.take(200))
                .put("sent", t.state.isNotEmpty()).put("state", t.state).put("unread", t.unread)
            if (all.size > 1) {
                // No number: a reply to it would reach only one of them. (PCs before 1.3 then don't let the user write.)
                o.put("number", "").put("name", all.joinToString(", ") { nameOf(it).ifEmpty { it } })
                    .put("group", JSONArray(all.map { JSONObject().put("number", it).put("name", nameOf(it)) }))
            } else {
                val number = all.firstOrNull() ?: t.address
                o.put("number", number).put("name", nameOf(number))
            }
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

    /** One page of a conversation, oldest first; [before] is the date of the oldest message already shown.
     * [showPictures]: the PC can show pictures (since 1.4); otherwise the text says that there are some. */
    fun messages(ctx: Context, thread: Long, before: Long, showPictures: Boolean): JSONObject {
        val list = ArrayList<JSONObject>()
        // In a group, say who wrote each message.
        val all = people(ctx, thread)[thread]
        val names = HashMap<String, String>()
        fun JSONObject.putFrom(group: Boolean, number: () -> String): JSONObject {
            if (!group || getBoolean("sent")) return this
            val from = number()
            return put("from", names.getOrPut(from) { name(ctx, from) }.ifEmpty { from })
        }
        ctx.contentResolver.query(Sms.CONTENT_URI, arrayOf(Sms.DATE, Sms.BODY, Sms.TYPE, Sms.ADDRESS), "${Sms.THREAD_ID}=? AND ${Sms.DATE}<? AND ${Sms.TYPE}<>${Sms.MESSAGE_TYPE_DRAFT}",
            arrayOf("$thread", "$before"), "${Sms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < PAGE) list += JSONObject().put("date", c.getLong(0))
                .put("text", c.getString(1).orEmpty()).putState(smsState(c.getInt(2)))
                .putFrom(all != null && all.size > 1) { c.getString(3).orEmpty() }
        }
        // Texts sent for the PC: add the ones Android hasn't stored yet, and why others failed.
        val oldest = if (list.size >= PAGE) list.last().getLong("date") else 0
        val mine = list.filter { it.getBoolean("sent") }.toMutableList()
        val (sentPictures, sentTexts) = Outgoing.of(ctx, thread).partition { it.picture }
        for (o in sentTexts) {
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
        fun JSONObject.putContent(text: String, pictures: List<Picture>) =
            if (showPictures) put("text", text).put("pictures", JSONArray(pictures.map { JSONObject().put("id", it.id).put("type", it.type) }))
            else put("text", listOfNotNull(text.ifEmpty { null }, attached(pictures.size).ifEmpty { null }).joinToString("\n"))
        val waiting = sentPictures.associateBy { it.mark }.toMutableMap()
        ctx.contentResolver.query(Mms.CONTENT_URI, arrayOf(Mms.DATE, Mms._ID, Mms.MESSAGE_BOX, Mms.TRANSACTION_ID), "${Mms.THREAD_ID}=? AND ${Mms.DATE}<=? AND ${Mms.MESSAGE_BOX}<>${Mms.MESSAGE_BOX_DRAFTS}",
            arrayOf("$thread", "${(before - 1) / 1000}"), "${Mms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < PAGE) list += JSONObject().put("date", c.getLong(0) * 1000)
                .apply { content(ctx, c.getLong(1)).let { (text, pictures) -> putContent(text, pictures) } }
                .apply {
                    val state = mmsState(c.getInt(2))
                    val o = c.getString(3)?.let { waiting.remove(it) }
                    putState(state, if (state == Outgoing.FAILED) o?.shownError.orEmpty() else "")
                    if (o != null) put("key", o.key)
                }.put("mms", true)
                .putFrom(if (all != null) all.size > 1 else groupOf(ctx, c.getLong(1), sent = false) != null) { mmsPeople(ctx, c.getLong(1)).first }
        }
        for (o in waiting.values) if (o.state != Outgoing.SENT && before == Long.MAX_VALUE && o.date >= oldest)
            list += JSONObject().put("date", o.date).putContent(o.text, listOf(Picture("out:${o.key}", runCatching { Outgoing.picture(ctx, o.key) }.getOrNull().let { if (it != null && Pictures.isGif(it)) "image/gif" else "image/jpeg" })))
                .putState(o.shown, o.shownError).put("mms", true).put("key", o.key)
        list.sortByDescending { it.getLong("date") }
        return JSONObject().put("messages", JSONArray(list.take(PAGE).reversed())).put("more", list.size >= PAGE)
    }

    private class Picture(val id: String, val type: String)

    private fun attached(n: Int) = if (n == 0) "" else if (n == 1) "[Attachment: see the phone]" else "[$n attachments: see the phone]"

    /** For the list of conversations. */
    fun withPicture(text: String, n: Int = 1) = "${if (n == 1) "[Picture]" else "[$n pictures]"} $text".trim()

    /** The text of a picture message, and its pictures. Anything else in it (a video, a contact) is only mentioned. */
    private fun content(ctx: Context, id: Long): Pair<String, List<Picture>> {
        val texts = ArrayList<String>()
        val pictures = ArrayList<Picture>()
        var others = 0
        ctx.contentResolver.query(Uri.parse("content://mms/$id/part"), arrayOf("ct", "text", "_id"), null, null, null)?.use { c ->
            while (c.moveToNext()) {
                val type = c.getString(0).orEmpty().lowercase()
                when {
                    type == "text/plain" -> c.getString(1)?.let { texts += it }
                    type == "application/smil" -> {}
                    type.startsWith("image/") -> pictures += Picture(c.getString(2), type)
                    else -> others++
                }
            }
        }
        if (others > 0) texts += attached(others)
        return texts.joinToString("\n") to pictures
    }

    /** The bytes of a picture that [messages] named. */
    fun picture(ctx: Context, id: String): ByteArray {
        if (id.startsWith("out:")) return Outgoing.picture(ctx, id.substring(4))
        val part = Uri.parse("content://mms/part/${id.toLongOrNull() ?: throw IOException("This picture is gone.")}")
        val type = ctx.contentResolver.query(part, arrayOf("ct"), null, null, null)?.use { if (it.moveToFirst()) it.getString(0) else null }
        if (type?.startsWith("image/", ignoreCase = true) != true) throw IOException("This picture is gone.")
        return ctx.contentResolver.openInputStream(part)?.use { it.readBytes() } ?: throw IOException("This picture is gone.")
    }

    /** The other person. In a sent message, "from" is the user. */
    private fun mmsAddress(ctx: Context, id: Long, sent: Boolean): String =
        mmsPeople(ctx, id).let { (from, to) -> if (sent) to.firstOrNull().orEmpty() else from.ifEmpty { to.firstOrNull().orEmpty() } }

    /** Who sent it (empty: this phone) and who got it. */
    private fun mmsPeople(ctx: Context, id: Long): Pair<String, List<String>> {
        var from = ""
        val to = ArrayList<String>()
        ctx.contentResolver.query(Uri.parse("content://mms/$id/addr"), arrayOf("address", "type"), null, null, null)?.use { c ->
            while (c.moveToNext()) {
                val a = c.getString(0).orEmpty()
                // 137 = from, 151 = to, 130 = cc, 129 = bcc
                if (a.isEmpty() || a == "insert-address-token") continue
                if (c.getInt(1) == 137) from = a else to += a
            }
        }
        return from to to.distinct()
    }
}
