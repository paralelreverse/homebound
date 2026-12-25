package io.github.homebound.restore

import android.content.ContentValues
import android.content.Context
import android.graphics.Color
import android.net.Uri
import android.provider.CalendarContract
import android.provider.CalendarContract.Calendars
import android.provider.CalendarContract.Events
import java.io.File
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.TimeZone

/**
 * Puts the events of calendar.ics back as local calendars on this phone, one per original
 * calendar, named "<name> (restored)".  Restoring again replaces those calendars, so nothing is
 * duplicated.  (Events of Google/Exchange calendars also come back by signing in to the account.)
 */
object CalendarRestore {
    private const val ACCOUNT = "Homebound"

    private val utc = SimpleDateFormat("yyyyMMdd'T'HHmmss'Z'", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }
    private val date = SimpleDateFormat("yyyyMMdd", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }

    private fun asSyncAdapter(uri: Uri): Uri = uri.buildUpon()
        .appendQueryParameter(CalendarContract.CALLER_IS_SYNCADAPTER, "true")
        .appendQueryParameter(Calendars.ACCOUNT_NAME, ACCOUNT)
        .appendQueryParameter(Calendars.ACCOUNT_TYPE, CalendarContract.ACCOUNT_TYPE_LOCAL)
        .build()

    private fun unescape(s: String) = Regex("""\\(.)""").replace(s) { m ->
        if (m.groupValues[1].equals("n", ignoreCase = true)) "\n" else m.groupValues[1]
    }

    /** Name of the calendar on this phone. A backup of a phone that was restored before already has such calendars. */
    private fun displayName(e: Map<String, String>): String {
        val name = e["CATEGORIES"]?.let(::unescape)?.takeIf { it.isNotBlank() } ?: "Calendar"
        return name.removeSuffix(" (restored)") + " (restored)"
    }

    /** RFC 5545 lines: unfold continuation lines that start with a space. */
    private fun lines(file: File): List<String> {
        val out = ArrayList<String>()
        file.bufferedReader().useLines { seq ->
            for (raw in seq) {
                val l = raw.trimEnd('\r')
                if ((l.startsWith(" ") || l.startsWith("\t")) && out.isNotEmpty()) out[out.size - 1] += l.substring(1)
                else out += l
            }
        }
        return out
    }

    private fun parseTime(value: String, allDay: Boolean): Long? = runCatching {
        if (allDay || value.length == 8) date.parse(value)!!.time
        else utc.parse(if (value.endsWith("Z")) value else value + "Z")!!.time
    }.getOrNull()

    fun restore(ctx: Context, file: File): String {
        val cr = ctx.contentResolver
        val all = ArrayList<Map<String, String>>()
        var cur: MutableMap<String, String>? = null
        for (line in lines(file)) {
            when {
                line == "BEGIN:VEVENT" -> cur = HashMap()
                line == "END:VEVENT" -> { cur?.let { all += it }; cur = null }
                cur != null -> {
                    val colon = line.indexOf(':')
                    if (colon <= 0) continue
                    val head = line.substring(0, colon)
                    val name = head.substringBefore(';').uppercase()
                    cur[name] = line.substring(colon + 1)
                    if (head.contains("VALUE=DATE") && !head.contains("VALUE=DATE-TIME")) cur["$name;DATE"] = "1"
                }
            }
        }
        val events = all.distinctBy { e ->
            listOf(displayName(e)) + listOf("SUMMARY", "DTSTART", "DTEND", "RRULE", "DESCRIPTION", "LOCATION").map { e[it] }
        }
        if (events.isEmpty()) return "No calendar events in the backup"

        // one local calendar per original calendar name; replace any earlier restore
        val names = events.map(::displayName).toSet()
        val ids = HashMap<String, Long>()
        for (display in names) {
            cr.delete(asSyncAdapter(Calendars.CONTENT_URI),
                "${Calendars.ACCOUNT_NAME}=? AND ${Calendars.ACCOUNT_TYPE}=? AND ${Calendars.CALENDAR_DISPLAY_NAME}=?",
                arrayOf(ACCOUNT, CalendarContract.ACCOUNT_TYPE_LOCAL, display))
            val v = ContentValues().apply {
                put(Calendars.ACCOUNT_NAME, ACCOUNT)
                put(Calendars.ACCOUNT_TYPE, CalendarContract.ACCOUNT_TYPE_LOCAL)
                put(Calendars.NAME, display)
                put(Calendars.CALENDAR_DISPLAY_NAME, display)
                put(Calendars.CALENDAR_COLOR, Color.rgb(58, 110, 165))
                put(Calendars.CALENDAR_ACCESS_LEVEL, Calendars.CAL_ACCESS_OWNER)
                put(Calendars.OWNER_ACCOUNT, ACCOUNT)
                put(Calendars.VISIBLE, 1)
                put(Calendars.SYNC_EVENTS, 1)
                put(Calendars.CALENDAR_TIME_ZONE, TimeZone.getDefault().id)
            }
            val uri = cr.insert(asSyncAdapter(Calendars.CONTENT_URI), v) ?: continue
            ids[display] = uri.lastPathSegment!!.toLong()
        }

        var added = 0
        val batch = ArrayList<ContentValues>()
        for (e in events) {
            val calId = ids[displayName(e)] ?: continue
            val allDay = e.containsKey("DTSTART;DATE")
            val start = e["DTSTART"]?.let { parseTime(it, allDay) } ?: continue
            val end = e["DTEND"]?.let { parseTime(it, allDay) }
            val rrule = e["RRULE"]?.takeIf { it.isNotBlank() }
            batch += ContentValues().apply {
                put(Events.CALENDAR_ID, calId)
                put(Events.TITLE, e["SUMMARY"]?.let(::unescape) ?: "")
                e["DESCRIPTION"]?.let { put(Events.DESCRIPTION, unescape(it)) }
                e["LOCATION"]?.let { put(Events.EVENT_LOCATION, unescape(it)) }
                put(Events.DTSTART, start)
                put(Events.ALL_DAY, if (allDay) 1 else 0)
                put(Events.EVENT_TIMEZONE, if (allDay) "UTC" else TimeZone.getDefault().id)
                if (rrule != null) {
                    // Android wants a duration rather than an end for repeating events
                    put(Events.RRULE, rrule)
                    e["EXDATE"]?.takeIf { it.isNotBlank() }?.let { put(Events.EXDATE, it) }
                    val dur = e["DURATION"] ?: if (end != null && end > start) {
                        if (allDay) "P${(end - start) / 86_400_000}D" else "P${(end - start) / 1000}S"
                    } else if (allDay) "P1D" else "PT1H"
                    put(Events.DURATION, dur)
                } else {
                    put(Events.DTEND, end ?: (start + if (allDay) 86_400_000L else 3_600_000L))
                }
            }
            if (batch.size >= 200) { added += cr.bulkInsert(asSyncAdapter(Events.CONTENT_URI), batch.toTypedArray()); batch.clear() }
        }
        if (batch.isNotEmpty()) added += cr.bulkInsert(asSyncAdapter(Events.CONTENT_URI), batch.toTypedArray())
        return "$added events restored into ${ids.size} calendar${if (ids.size == 1) "" else "s"}"
    }
}
