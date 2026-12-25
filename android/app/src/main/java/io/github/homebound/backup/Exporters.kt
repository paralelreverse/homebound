package io.github.homebound.backup

import android.Manifest
import android.content.Context
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.database.Cursor
import android.net.Uri
import android.os.Build
import android.provider.CalendarContract
import android.provider.CallLog
import android.provider.ContactsContract
import android.provider.Telephony
import android.util.Base64
import androidx.core.content.ContextCompat
import io.github.homebound.data.Category
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.Writer
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.UUID

/**
 * Data that doesn't live in files is exported to files the PC stores as dated snapshots:
 *  - exports/sms.xml       SMS + MMS (same XML layout as the popular "SMS Backup & Restore" app)
 *  - exports/calls.xml     call log (same layout)
 *  - exports/contacts.vcf  all contacts as vCards (any contacts app can import it)
 *  - exports/calendar.ics  all calendar events (iCalendar)
 *  - apps/apps.json        list of installed apps, plus the APK files of user-installed apps
 */
object Exporters {
    private val readable = SimpleDateFormat("dd MMM yyyy HH:mm:ss", Locale.US)

    fun granted(ctx: Context, perm: String) =
        ContextCompat.checkSelfPermission(ctx, perm) == PackageManager.PERMISSION_GRANTED

    private fun dir(ctx: Context) = File(ctx.cacheDir, "exports").apply { mkdirs() }

    private fun item(path: String, f: File, c: Category) = Item(path, f, c, f.length(), f.lastModified())

    fun run(ctx: Context, enabled: Set<Category>, log: (String) -> Unit): List<Item> {
        val out = ArrayList<Item>()
        fun attempt(c: Category, perm: String?, what: String, block: () -> Item?) {
            if (c !in enabled) return
            if (perm != null && !granted(ctx, perm)) {
                log("$what skipped: permission not granted")
                return
            }
            try {
                block()?.let { out += it }
            } catch (e: Exception) {
                log("$what export failed: ${e.message}")
            }
        }
        attempt(Category.MESSAGES, Manifest.permission.READ_SMS, "Messages") {
            val f = File(dir(ctx), "sms.xml"); sms(ctx, f); item("exports/sms.xml", f, Category.MESSAGES)
        }
        attempt(Category.CALLS, Manifest.permission.READ_CALL_LOG, "Call log") {
            val f = File(dir(ctx), "calls.xml"); calls(ctx, f); item("exports/calls.xml", f, Category.CALLS)
        }
        attempt(Category.CONTACTS, Manifest.permission.READ_CONTACTS, "Contacts") {
            val f = File(dir(ctx), "contacts.vcf"); contacts(ctx, f); item("exports/contacts.vcf", f, Category.CONTACTS)
        }
        attempt(Category.CALENDAR, Manifest.permission.READ_CALENDAR, "Calendar") {
            val f = File(dir(ctx), "calendar.ics"); calendar(ctx, f); item("exports/calendar.ics", f, Category.CALENDAR)
        }
        if (Category.APPS in enabled) {
            try {
                out += apps(ctx)
            } catch (e: Exception) {
                log("Apps export failed: ${e.message}")
            }
        }
        return out
    }

    // ------------------------------------------------------------- helpers
    private fun esc(s: String?): String {
        if (s == null) return "null"
        val b = StringBuilder(s.length + 16)
        for (ch in s) when (ch) {
            '&' -> b.append("&amp;")
            '<' -> b.append("&lt;")
            '>' -> b.append("&gt;")
            '"' -> b.append("&quot;")
            '\n' -> b.append("&#10;")
            '\r' -> b.append("&#13;")
            '\t' -> b.append("&#9;")
            '\uFFFE', '\uFFFF' -> {}
            else -> if (ch.code >= 0x20) b.append(ch)
        }
        return b.toString()
    }

    private fun Writer.attr(name: String, value: Any?) {
        write(" "); write(name); write("=\""); write(esc(value?.toString())); write("\"")
    }

    private fun Cursor.str(col: String): String? {
        val i = getColumnIndex(col)
        return if (i < 0 || isNull(i)) null else getString(i)
    }

    private fun Cursor.long(col: String): Long? {
        val i = getColumnIndex(col)
        return if (i < 0 || isNull(i)) null else getLong(i)
    }

    private fun count(ctx: Context, uri: Uri, selection: String? = null): Int =
        ctx.contentResolver.query(uri, arrayOf("_id"), selection, null, null)?.use { it.count } ?: 0

    /** Newest "date" value in a table (0 when empty or unreadable). */
    private fun newest(ctx: Context, uri: Uri): Long = runCatching {
        ctx.contentResolver.query(uri, arrayOf("date"), null, null, "date DESC")?.use {
            if (it.moveToFirst()) it.getLong(0) else 0L
        } ?: 0L
    }.getOrDefault(0L)

    /** Header attributes derived from the data, not the clock, so an unchanged mailbox exports byte-identical
     *  files and the PC doesn't store a new snapshot on every run. */
    private fun header(w: Writer, kind: String, total: Int, newest: Long) {
        w.attr("count", total)
        w.attr("backup_set", UUID.nameUUIDFromBytes("$kind:$total:$newest".toByteArray()))
        w.attr("backup_date", if (newest > 0) newest else 0)
    }

    // ------------------------------------------------------------------ SMS
    private fun sms(ctx: Context, out: File) {
        val cr = ctx.contentResolver
        val total = count(ctx, Telephony.Sms.CONTENT_URI) + count(ctx, Telephony.Mms.CONTENT_URI)
        val newest = maxOf(newest(ctx, Telephony.Sms.CONTENT_URI), newest(ctx, Telephony.Mms.CONTENT_URI) * 1000)
        out.bufferedWriter().use { w ->
            w.write("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n<smses")
            header(w, "sms", total, newest)
            w.attr("type", "full"); w.write(">\n")
            cr.query(Telephony.Sms.CONTENT_URI, null, null, null, "date ASC")?.use { c ->
                while (c.moveToNext()) {
                    val date = c.long("date") ?: 0
                    w.write("  <sms")
                    w.attr("protocol", c.str("protocol") ?: "0")
                    w.attr("address", c.str("address"))
                    w.attr("date", date)
                    w.attr("type", c.str("type"))
                    w.attr("subject", c.str("subject"))
                    w.attr("body", c.str("body"))
                    w.attr("toa", "null"); w.attr("sc_toa", "null")
                    w.attr("service_center", c.str("service_center"))
                    w.attr("read", c.str("read") ?: "1")
                    w.attr("status", c.str("status") ?: "-1")
                    w.attr("locked", c.str("locked") ?: "0")
                    w.attr("date_sent", c.str("date_sent") ?: "0")
                    w.attr("sub_id", c.str("sub_id") ?: "-1")
                    w.attr("readable_date", readable.format(Date(date)))
                    w.attr("contact_name", "(Unknown)")
                    w.write(" />\n")
                }
            }
            cr.query(Telephony.Mms.CONTENT_URI, null, null, null, "date ASC")?.use { c ->
                while (c.moveToNext()) mms(ctx, c, w)
            }
            w.write("</smses>\n")
        }
    }

    private fun mms(ctx: Context, c: Cursor, w: Writer) {
        val cr = ctx.contentResolver
        val id = c.long("_id") ?: return
        val dateMs = (c.long("date") ?: 0) * 1000
        val addrs = ArrayList<Triple<String, String, String>>()
        cr.query(Uri.parse("content://mms/$id/addr"), null, null, null, null)?.use { a ->
            while (a.moveToNext()) addrs += Triple(a.str("address") ?: "", a.str("type") ?: "", a.str("charset") ?: "106")
        }
        val others = addrs.map { it.first }.filter { it.isNotBlank() && it != "insert-address-token" }.distinct()
        w.write("  <mms")
        for (col in c.columnNames) {
            if (col in setOf("_id", "thread_id", "date", "date_sent")) continue
            w.attr(col, c.str(col))
        }
        w.attr("date", dateMs)
        w.attr("date_sent", (c.long("date_sent") ?: 0) * 1000)
        w.attr("address", others.joinToString("~"))
        w.attr("readable_date", readable.format(Date(dateMs)))
        w.attr("contact_name", "(Unknown)")
        w.write(">\n    <parts>\n")
        cr.query(Uri.parse("content://mms/part"), null, "mid=?", arrayOf(id.toString()), "seq ASC")?.use { p ->
            while (p.moveToNext()) {
                val partId = p.long("_id") ?: continue
                val ct = p.str("ct") ?: ""
                w.write("      <part")
                for (col in listOf("seq", "ct", "name", "chset", "cd", "fn", "cid", "cl", "ctt_s", "ctt_t", "text")) {
                    w.attr(col, p.str(col))
                }
                if (p.str("_data") != null && ct != "text/plain" && ct != "application/smil") {
                    val bytes = runCatching {
                        cr.openInputStream(Uri.parse("content://mms/part/$partId"))?.use { it.readBytes() }
                    }.getOrNull()
                    if (bytes != null && bytes.size < 64 * 1024 * 1024) w.attr("data", Base64.encodeToString(bytes, Base64.NO_WRAP))
                }
                w.write(" />\n")
            }
        }
        w.write("    </parts>\n    <addrs>\n")
        for ((address, type, charset) in addrs) {
            w.write("      <addr"); w.attr("address", address); w.attr("type", type); w.attr("charset", charset); w.write(" />\n")
        }
        w.write("    </addrs>\n  </mms>\n")
    }

    // ------------------------------------------------------------- call log
    private fun calls(ctx: Context, out: File) {
        val total = count(ctx, CallLog.Calls.CONTENT_URI)
        val newest = newest(ctx, CallLog.Calls.CONTENT_URI)
        out.bufferedWriter().use { w ->
            w.write("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n<calls")
            header(w, "calls", total, newest)
            w.attr("type", "full"); w.write(">\n")
            ctx.contentResolver.query(CallLog.Calls.CONTENT_URI, null, null, null, "date ASC")?.use { c ->
                while (c.moveToNext()) {
                    val date = c.long(CallLog.Calls.DATE) ?: 0
                    w.write("  <call")
                    w.attr("number", c.str(CallLog.Calls.NUMBER) ?: "")
                    w.attr("duration", c.str(CallLog.Calls.DURATION) ?: "0")
                    w.attr("date", date)
                    w.attr("type", c.str(CallLog.Calls.TYPE))
                    w.attr("presentation", c.str(CallLog.Calls.NUMBER_PRESENTATION) ?: "1")
                    w.attr("subscription_id", c.str(CallLog.Calls.PHONE_ACCOUNT_ID))
                    w.attr("post_dial_digits", c.str("post_dial_digits") ?: "")
                    w.attr("readable_date", readable.format(Date(date)))
                    w.attr("contact_name", c.str(CallLog.Calls.CACHED_NAME) ?: "(Unknown)")
                    w.write(" />\n")
                }
            }
            w.write("</calls>\n")
        }
    }

    // ------------------------------------------------------------- contacts
    private fun contacts(ctx: Context, out: File) {
        val cr = ctx.contentResolver
        out.outputStream().buffered().use { os ->
            cr.query(ContactsContract.Contacts.CONTENT_URI, arrayOf(ContactsContract.Contacts.LOOKUP_KEY),
                null, null, ContactsContract.Contacts._ID + " ASC")?.use { c ->
                while (c.moveToNext()) {
                    val key = c.getString(0) ?: continue
                    runCatching {
                        cr.openInputStream(Uri.withAppendedPath(ContactsContract.Contacts.CONTENT_VCARD_URI, key))
                            ?.use { it.copyTo(os) }
                    }
                }
            }
        }
    }

    // ------------------------------------------------------------- calendar
    private val icsUtc = SimpleDateFormat("yyyyMMdd'T'HHmmss'Z'", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }
    private val icsDate = SimpleDateFormat("yyyyMMdd", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }

    private fun icsText(s: String) = s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
        .replace("\r\n", "\\n").replace("\n", "\\n")

    private fun Writer.icsLine(line: String) {
        // fold at 75 octets as RFC 5545 requires
        var rest = line
        var first = true
        while (true) {
            val limit = if (first) 75 else 74
            var cut = 0
            var bytes = 0
            while (cut < rest.length) {
                val n = rest[cut].toString().toByteArray().size
                if (bytes + n > limit) break
                bytes += n; cut++
            }
            if (cut < rest.length && cut > 0 && Character.isHighSurrogate(rest[cut - 1])) cut--
            write(if (first) "" else " ")
            write(rest.substring(0, cut)); write("\r\n")
            rest = rest.substring(cut)
            first = false
            if (rest.isEmpty()) break
        }
    }

    private fun calendar(ctx: Context, out: File) {
        // Dates that were deleted or changed in a repeating event are events of their own, which point to it.
        val changed = HashMap<Long, MutableList<Long>>()
        ctx.contentResolver.query(CalendarContract.Events.CONTENT_URI,
            arrayOf(CalendarContract.Events.ORIGINAL_ID, CalendarContract.Events.ORIGINAL_INSTANCE_TIME),
            CalendarContract.Events.DELETED + "=0 AND " + CalendarContract.Events.ORIGINAL_ID + " IS NOT NULL",
            null, CalendarContract.Events.ORIGINAL_INSTANCE_TIME + " ASC")?.use { c ->
            while (c.moveToNext()) if (!c.isNull(1)) changed.getOrPut(c.getLong(0)) { ArrayList() } += c.getLong(1)
        }
        out.bufferedWriter().use { w ->
            w.icsLine("BEGIN:VCALENDAR"); w.icsLine("VERSION:2.0"); w.icsLine("PRODID:-//Homebound//Android backup//EN")
            ctx.contentResolver.query(CalendarContract.Events.CONTENT_URI, null,
                CalendarContract.Events.DELETED + "=0", null, CalendarContract.Events.DTSTART + " ASC, _id ASC")?.use { c ->
                while (c.moveToNext()) {
                    if (c.long(CalendarContract.Events.ORIGINAL_ID) != null &&
                        c.long(CalendarContract.Events.STATUS) == CalendarContract.Events.STATUS_CANCELED.toLong()) continue
                    val start = c.long(CalendarContract.Events.DTSTART) ?: continue
                    val allDay = (c.long(CalendarContract.Events.ALL_DAY) ?: 0) == 1L
                    w.icsLine("BEGIN:VEVENT")
                    w.icsLine("UID:${c.long("_id")}-${c.long(CalendarContract.Events.CALENDAR_ID)}@homebound")
                    // Not the time of this backup: an unchanged calendar must give the same file, or the PC keeps a new copy each time.
                    w.icsLine("DTSTAMP:${icsUtc.format(Date(start))}")
                    if (allDay) w.icsLine("DTSTART;VALUE=DATE:${icsDate.format(Date(start))}")
                    else w.icsLine("DTSTART:${icsUtc.format(Date(start))}")
                    val end = c.long(CalendarContract.Events.DTEND)
                    val duration = c.str(CalendarContract.Events.DURATION)
                    when {
                        end != null && end > 0 ->
                            w.icsLine(if (allDay) "DTEND;VALUE=DATE:${icsDate.format(Date(end))}" else "DTEND:${icsUtc.format(Date(end))}")
                        !duration.isNullOrBlank() -> w.icsLine("DURATION:$duration")
                    }
                    c.str(CalendarContract.Events.TITLE)?.let { w.icsLine("SUMMARY:${icsText(it)}") }
                    c.str(CalendarContract.Events.DESCRIPTION)?.takeIf { it.isNotBlank() }?.let { w.icsLine("DESCRIPTION:${icsText(it)}") }
                    c.str(CalendarContract.Events.EVENT_LOCATION)?.takeIf { it.isNotBlank() }?.let { w.icsLine("LOCATION:${icsText(it)}") }
                    c.str(CalendarContract.Events.RRULE)?.takeIf { it.isNotBlank() }?.let { w.icsLine("RRULE:$it") }
                    val except = changed[c.long("_id")].orEmpty().map { (if (allDay) icsDate else icsUtc).format(Date(it)) } +
                        c.str(CalendarContract.Events.EXDATE).orEmpty().split(',').map { it.trim() }
                            .filter { it.matches(if (allDay) Regex("\\d{8}") else Regex("\\d{8}T\\d{6}Z")) }
                    if (except.isNotEmpty())
                        w.icsLine((if (allDay) "EXDATE;VALUE=DATE:" else "EXDATE:") + except.distinct().joinToString(","))
                    c.str(CalendarContract.Events.CALENDAR_DISPLAY_NAME)?.let { w.icsLine("CATEGORIES:${icsText(it)}") }
                    w.icsLine("END:VEVENT")
                }
            }
            w.icsLine("END:VCALENDAR")
        }
    }

    // ----------------------------------------------------------------- apps
    @Suppress("DEPRECATION")
    private fun apps(ctx: Context): List<Item> {
        val pm = ctx.packageManager
        val packages = if (Build.VERSION.SDK_INT >= 33) pm.getInstalledPackages(PackageManager.PackageInfoFlags.of(0))
        else pm.getInstalledPackages(0)
        val list = JSONArray()
        val items = ArrayList<Item>()
        for (pi in packages.sortedBy { it.packageName }) {
            val ai = pi.applicationInfo ?: continue
            val system = ai.flags and ApplicationInfo.FLAG_SYSTEM != 0
            val installer = runCatching {
                if (Build.VERSION.SDK_INT >= 30) pm.getInstallSourceInfo(pi.packageName).installingPackageName
                else pm.getInstallerPackageName(pi.packageName)
            }.getOrNull()
            val apks = listOfNotNull(ai.sourceDir) + (ai.splitSourceDirs?.toList() ?: emptyList())
            list.put(JSONObject()
                .put("package", pi.packageName)
                .put("label", runCatching { pm.getApplicationLabel(ai).toString() }.getOrDefault(pi.packageName))
                .put("version_name", pi.versionName ?: "")
                .put("version_code", if (Build.VERSION.SDK_INT >= 28) pi.longVersionCode else pi.versionCode.toLong())
                .put("system", system).put("installer", installer ?: JSONObject.NULL)
                .put("first_install", pi.firstInstallTime).put("last_update", pi.lastUpdateTime)
                .put("apks", JSONArray(apks.map { File(it).name })))
            // Only apps the user installed: system apps (also updated ones such as Play services)
            // come with every phone and update from the store.
            if (system || pi.packageName == ctx.packageName) continue
            for (apk in apks) {
                val f = File(apk)
                if (f.canRead()) items += item("apps/${pi.packageName}/${f.name}", f, Category.APPS)
            }
        }
        val f = File(dir(ctx), "apps.json")
        f.writeText(list.toString(1))
        return listOf(item("apps/apps.json", f, Category.APPS)) + items
    }
}
