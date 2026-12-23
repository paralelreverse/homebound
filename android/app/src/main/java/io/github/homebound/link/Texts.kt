package io.github.homebound.link

import android.content.Context
import android.net.Uri
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.provider.ContactsContract.PhoneLookup
import android.provider.Telephony.Mms
import android.provider.Telephony.Sms
import android.telephony.SmsManager
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException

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
        class T(val date: Long, val text: String, val address: String, val sent: Boolean, var unread: Int)
        val threads = LinkedHashMap<Long, T>()
        ctx.contentResolver.query(Sms.CONTENT_URI, arrayOf(Sms.THREAD_ID, Sms.DATE, Sms.BODY, Sms.ADDRESS, Sms.TYPE, Sms.READ),
            null, null, "${Sms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && (threads.size < 100 || c.position < 3000)) {
                val t = threads.getOrPut(c.getLong(0)) {
                    if (threads.size >= 100) return@use
                    T(c.getLong(1), c.getString(2).orEmpty(), c.getString(3).orEmpty(), c.getInt(4) != Sms.MESSAGE_TYPE_INBOX, 0)
                }
                if (c.getInt(5) == 0 && c.getInt(4) == Sms.MESSAGE_TYPE_INBOX) t.unread++
            }
        }
        ctx.contentResolver.query(Mms.CONTENT_URI, arrayOf(Mms.THREAD_ID, Mms.DATE, Mms._ID, Mms.MESSAGE_BOX),
            null, null, "${Mms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < 300) {
                val thread = c.getLong(0)
                val date = c.getLong(1) * 1000
                val old = threads[thread]
                if (old != null && old.date >= date) continue
                val id = c.getLong(2)
                threads[thread] = T(date, mmsText(ctx, id), old?.address?.ifEmpty { null } ?: mmsAddress(ctx, id),
                    c.getInt(3) != Mms.MESSAGE_BOX_INBOX, old?.unread ?: 0)
            }
        }
        val names = HashMap<String, String>()
        return JSONObject().put("threads", JSONArray(threads.entries.sortedByDescending { it.value.date }.take(100).map { (id, t) ->
            JSONObject().put("id", id).put("number", t.address).put("date", t.date).put("text", t.text.take(200))
                .put("name", names.getOrPut(t.address) { name(ctx, t.address) }).put("sent", t.sent).put("unread", t.unread)
        }))
    }

    /** One page of a conversation, oldest first; [before] is the date of the oldest message already shown. */
    fun messages(ctx: Context, thread: Long, before: Long): JSONObject {
        val list = ArrayList<JSONObject>()
        ctx.contentResolver.query(Sms.CONTENT_URI, arrayOf(Sms.DATE, Sms.BODY, Sms.TYPE), "${Sms.THREAD_ID}=? AND ${Sms.DATE}<?",
            arrayOf("$thread", "$before"), "${Sms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < PAGE) list += JSONObject().put("date", c.getLong(0))
                .put("text", c.getString(1).orEmpty()).put("sent", c.getInt(2) != Sms.MESSAGE_TYPE_INBOX)
                .put("failed", c.getInt(2) == Sms.MESSAGE_TYPE_FAILED)
        }
        ctx.contentResolver.query(Mms.CONTENT_URI, arrayOf(Mms.DATE, Mms._ID, Mms.MESSAGE_BOX), "${Mms.THREAD_ID}=? AND ${Mms.DATE}<?",
            arrayOf("$thread", "${before / 1000}"), "${Mms.DATE} DESC")?.use { c ->
            while (c.moveToNext() && c.position < PAGE) list += JSONObject().put("date", c.getLong(0) * 1000)
                .put("text", mmsText(ctx, c.getLong(1))).put("sent", c.getInt(2) != Mms.MESSAGE_BOX_INBOX)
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

    /** Android itself stores the sent message, because Mobile Link isn't the messaging app. */
    @Suppress("DEPRECATION")
    fun send(ctx: Context, number: String, text: String) {
        if (number.isBlank() || text.isBlank()) throw IOException("Nothing to send.")
        val sms = if (android.os.Build.VERSION.SDK_INT >= 31) ctx.getSystemService(SmsManager::class.java) else SmsManager.getDefault()
        val parts = sms.divideMessage(text)
        if (parts.size > 1) sms.sendMultipartTextMessage(number, null, parts, null, null)
        else sms.sendTextMessage(number, null, text, null, null)
    }
}
