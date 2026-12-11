package io.github.homebound.restore

import android.content.ContentValues
import android.content.Context
import android.provider.CallLog
import android.util.Xml
import org.xmlpull.v1.XmlPullParser
import java.io.File

/** Writes calls.xml (SMS Backup & Restore layout) back into the call log, skipping calls already there. */
object CallLogRestore {
    fun restore(ctx: Context, file: File): String {
        val cr = ctx.contentResolver
        val existing = HashSet<String>()
        cr.query(CallLog.Calls.CONTENT_URI, arrayOf(CallLog.Calls.NUMBER, CallLog.Calls.DATE), null, null, null)?.use { c ->
            while (c.moveToNext()) existing += "${c.getString(0)}|${c.getLong(1)}"
        }
        val batch = ArrayList<ContentValues>()
        var added = 0
        var skipped = 0
        fun flush() {
            if (batch.isEmpty()) return
            added += cr.bulkInsert(CallLog.Calls.CONTENT_URI, batch.toTypedArray())
            batch.clear()
        }
        file.inputStream().buffered().use { input ->
            val x = Xml.newPullParser()
            x.setInput(input, "UTF-8")
            while (x.next() != XmlPullParser.END_DOCUMENT) {
                if (x.eventType != XmlPullParser.START_TAG || x.name != "call") continue
                fun a(n: String) = x.getAttributeValue(null, n)?.takeIf { it != "null" }
                val number = a("number") ?: ""
                val date = a("date")?.toLongOrNull() ?: continue
                if (!existing.add("$number|$date")) { skipped++; continue }
                batch += ContentValues().apply {
                    put(CallLog.Calls.NUMBER, number)
                    put(CallLog.Calls.DATE, date)
                    put(CallLog.Calls.DURATION, a("duration")?.toLongOrNull() ?: 0)
                    put(CallLog.Calls.TYPE, a("type")?.toIntOrNull() ?: CallLog.Calls.INCOMING_TYPE)
                    put(CallLog.Calls.NUMBER_PRESENTATION, a("presentation")?.toIntOrNull() ?: CallLog.Calls.PRESENTATION_ALLOWED)
                    a("contact_name")?.takeIf { it != "(Unknown)" }?.let { put(CallLog.Calls.CACHED_NAME, it) }
                    put(CallLog.Calls.NEW, 0)
                    put(CallLog.Calls.IS_READ, 1)
                }
                if (batch.size >= 200) flush()
            }
        }
        flush()
        return "$added calls restored" + if (skipped > 0) " ($skipped were already there)" else ""
    }
}
