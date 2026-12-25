package io.github.homebound.restore

import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.provider.Telephony
import android.util.Base64
import android.util.Xml
import org.xmlpull.v1.XmlPullParser
import java.io.File

/**
 * Writes sms.xml (SMS Backup & Restore layout) back into the phone's message store.
 * Android only lets the default SMS app do that, so the UI makes Proto-link the default
 * messaging app for the duration and then asks the user to switch back.
 */
object SmsRestore {
    // MMS columns that are safe to copy into the provider (ids, threads and dates are handled separately)
    private val MMS_COLUMNS = setOf("msg_box", "read", "seen", "sub", "sub_cs", "ct_t", "ct_l", "m_type", "m_id",
        "tr_id", "m_cls", "m_size", "pri", "rr", "rpt_a", "resp_st", "st", "exp", "retr_st", "retr_txt",
        "retr_txt_cs", "read_status", "ct_cls", "resp_txt", "d_tm", "d_rpt", "locked", "v", "text_only", "sub_id")
    private const val FROM = "137"  // type of the sender's address in a picture message
    private val PART_COLUMNS = listOf("seq", "ct", "name", "chset", "cd", "fn", "cid", "cl", "ctt_s", "ctt_t", "text")

    fun restore(ctx: Context, file: File, progress: (Int) -> Unit = {}): String {
        val cr = ctx.contentResolver
        val existingSms = HashSet<String>()
        cr.query(Telephony.Sms.CONTENT_URI, arrayOf("address", "date", "type"), null, null, null)?.use { c ->
            while (c.moveToNext()) existingSms += "${c.getString(0)}|${c.getLong(1)}|${c.getInt(2)}"
        }
        // Several picture messages can arrive in the same second, so the time alone isn't enough.
        val existingMms = HashSet<String>()
        cr.query(Telephony.Mms.CONTENT_URI, arrayOf("date", "msg_box", "m_id"), null, null, null)?.use { c ->
            while (c.moveToNext()) existingMms += "${c.getLong(0)}|${c.getInt(1)}|${c.getString(2) ?: ""}"
        }
        val self = ownNumbers(file) + "insert-address-token"
        var sms = 0
        var mms = 0
        var skipped = 0
        val batch = ArrayList<ContentValues>()
        fun flush() {
            if (batch.isEmpty()) return
            sms += cr.bulkInsert(Telephony.Sms.CONTENT_URI, batch.toTypedArray())
            batch.clear()
            progress(sms + mms)
        }

        file.inputStream().buffered().use { input ->
            val x = Xml.newPullParser()
            x.setInput(input, "UTF-8")
            var mmsAttrs: Map<String, String>? = null
            val parts = ArrayList<Map<String, String>>()
            val addrs = ArrayList<Map<String, String>>()
            while (x.next() != XmlPullParser.END_DOCUMENT) {
                when (x.eventType) {
                    XmlPullParser.START_TAG -> when (x.name) {
                        "sms" -> {
                            val a = attrs(x)
                            val date = a["date"]?.toLongOrNull() ?: continue
                            val type = a["type"]?.toIntOrNull() ?: Telephony.Sms.MESSAGE_TYPE_INBOX
                            val address = a["address"] ?: ""
                            if (!existingSms.add("$address|$date|$type")) { skipped++; continue }
                            batch += ContentValues().apply {
                                put("address", address)
                                put("body", a["body"] ?: "")
                                put("date", date)
                                a["date_sent"]?.toLongOrNull()?.let { put("date_sent", it) }
                                put("type", type)
                                put("read", a["read"]?.toIntOrNull() ?: 1)
                                put("seen", 1)
                                put("status", a["status"]?.toIntOrNull() ?: -1)
                                put("locked", a["locked"]?.toIntOrNull() ?: 0)
                                a["subject"]?.let { put("subject", it) }
                                a["service_center"]?.let { put("service_center", it) }
                            }
                            if (batch.size >= 200) flush()
                        }
                        "mms" -> { mmsAttrs = attrs(x); parts.clear(); addrs.clear() }
                        "part" -> if (mmsAttrs != null) parts += attrs(x)
                        "addr" -> if (mmsAttrs != null) addrs += attrs(x)
                    }
                    XmlPullParser.END_TAG -> if (x.name == "mms" && mmsAttrs != null) {
                        val a = mmsAttrs!!
                        mmsAttrs = null
                        val dateMs = a["date"]?.toLongOrNull() ?: continue
                        val key = "${dateMs / 1000}|${a["msg_box"] ?: Telephony.Mms.MESSAGE_BOX_INBOX}|${a["m_id"] ?: ""}"
                        if (key in existingMms) { skipped++; continue }
                        flush()
                        if (insertMms(ctx, a, parts, addrs, self)) { mms++; existingMms += key }
                        if (mms % 20 == 0) progress(sms + mms)
                    }
                }
            }
        }
        flush()
        return "$sms text messages and $mms MMS restored" + if (skipped > 0) " ($skipped were already there)" else ""
    }

    private fun received(mms: Map<String, String>) =
        (mms["msg_box"]?.toIntOrNull() ?: Telephony.Mms.MESSAGE_BOX_INBOX) == Telephony.Mms.MESSAGE_BOX_INBOX

    /**
     * The numbers of the phone the backup is from. Picture messages list them next to the other people, and with them
     * a message from one person would become a group. They are the sender of what was sent, and the only one who got a
     * message that wasn't sent to a group. Who wrote to somebody else is another person: some phones leave the own
     * number out, and then the only one listed can be another member of the group.
     */
    private fun ownNumbers(file: File): Set<String> {
        val own = HashSet<String>()
        val maybe = HashSet<String>()
        val others = HashSet<String>()
        file.inputStream().buffered().use { input ->
            val x = Xml.newPullParser()
            x.setInput(input, "UTF-8")
            var received = true
            val from = HashSet<String>()
            val to = HashSet<String>()
            while (x.next() != XmlPullParser.END_DOCUMENT) {
                if (x.eventType == XmlPullParser.START_TAG && x.name == "mms") {
                    received = received(attrs(x)); from.clear(); to.clear()
                } else if (x.eventType == XmlPullParser.START_TAG && x.name == "addr") {
                    val a = attrs(x)
                    a["address"]?.takeIf { it.isNotBlank() }?.let { if (a["type"] == FROM) from += it else to += it }
                } else if (x.eventType == XmlPullParser.END_TAG && x.name == "mms") {
                    if (!received) own += from
                    else {
                        if (to.size == 1) maybe += to
                        if (to.any { it !in from }) others += from
                    }
                }
            }
        }
        return own + (maybe - others)
    }

    private fun attrs(x: XmlPullParser): Map<String, String> {
        val m = HashMap<String, String>(x.attributeCount * 2)
        for (i in 0 until x.attributeCount) {
            val v = x.getAttributeValue(i)
            if (v != null && v != "null") m[x.getAttributeName(i)] = v
        }
        return m
    }

    private fun insertMms(ctx: Context, a: Map<String, String>, parts: List<Map<String, String>>,
                          addrs: List<Map<String, String>>, self: Set<String>): Boolean {
        val cr = ctx.contentResolver
        val all = addrs.filter { !it["address"].isNullOrBlank() && it["address"] != "insert-address-token" }
        val others = all.map { it["address"]!! }.filter { it !in self }.toSet()
            // Nobody else: the user wrote to their own number.
            .ifEmpty { all.filter { (it["type"] == FROM) == received(a) }.map { it["address"]!! }.toSet() }
            .ifEmpty { a["address"]?.split('~')?.filter { it.isNotBlank() }?.toSet() ?: emptySet() }
        if (others.isEmpty()) return false
        val thread = runCatching { Telephony.Threads.getOrCreateThreadId(ctx, others) }.getOrNull() ?: return false
        val v = ContentValues()
        for ((k, value) in a) if (k in MMS_COLUMNS) v.put(k, value)
        v.put("thread_id", thread)
        v.put("date", (a["date"]!!.toLong()) / 1000)
        a["date_sent"]?.toLongOrNull()?.let { v.put("date_sent", it / 1000) }
        if (!v.containsKey("msg_box")) v.put("msg_box", Telephony.Mms.MESSAGE_BOX_INBOX)
        val uri = cr.insert(Telephony.Mms.CONTENT_URI, v) ?: return false
        val id = uri.lastPathSegment ?: return false
        for (p in parts) {
            val pv = ContentValues()
            for (k in PART_COLUMNS) p[k]?.let { pv.put(k, it) }
            pv.put("mid", id)
            val partUri = cr.insert(Uri.parse("content://mms/$id/part"), pv) ?: continue
            val data = p["data"] ?: continue
            runCatching {
                cr.openOutputStream(partUri)?.use { it.write(Base64.decode(data, Base64.DEFAULT)) }
            }
        }
        for (ad in addrs) {
            val av = ContentValues().apply {
                put("address", ad["address"] ?: "")
                put("type", ad["type"] ?: "137")
                put("charset", ad["charset"] ?: "106")
                put("msg_id", id)
            }
            cr.insert(Uri.parse("content://mms/$id/addr"), av)
        }
        return true
    }
}
