package io.github.homebound.restore

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.MediaScannerConnection
import android.os.Build
import io.github.homebound.backup.CancelledException
import io.github.homebound.backup.BackupEngine
import io.github.homebound.backup.Progress
import io.github.homebound.backup.Volumes
import io.github.homebound.backup.formatBytes
import io.github.homebound.backup.sha256File
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Category
import io.github.homebound.data.LocalIndex
import io.github.homebound.data.Settings
import io.github.homebound.net.ApiException
import io.github.homebound.net.Discovery
import io.github.homebound.net.ServerApi
import io.github.homebound.util.Permissions
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.util.concurrent.atomic.AtomicBoolean

/** What the user picked on the restore screen. */
data class RestoreRequest(
    val sourceId: String,
    val sourceName: String,
    val categories: Set<String>,
    /** Videos: take the PC's phone-sized copy when there is one (the 4K original stays on the PC). */
    val smallVideos: Boolean,
    /** Also files that were deleted on the backed-up phone after they were backed up. */
    val includeDeleted: Boolean = false,
    /** Only the single files in [RestoreState.pickedFile], instead of whole categories. */
    val picked: Boolean = false,
)

/**
 * Brings a phone's backup back onto this phone (typically a new one):
 *
 *  - photos, videos, music and files go back to the same folders, with their dates
 *    (videos as phone-sized copies if wanted); files already here are left alone
 *  - call log and calendar are written back directly
 *  - messages, contacts and apps are downloaded and offered as steps, because Android has the
 *    user confirm those (default SMS app, the contacts importer, the app installer)
 *
 * Every restored file goes into the local index with its checksum, and the PC recognises the
 * content on the next backup, so nothing is uploaded again.
 */
class RestoreEngine(
    private val ctx: Context,
    private val request: RestoreRequest,
    private val cancelled: () -> Boolean,
    private val progress: (Progress) -> Unit,
) {
    companion object {
        private val running = AtomicBoolean(false)
        val isRunning get() = running.get()

        val FILE_CATEGORIES = setOf(Category.PHOTOS, Category.VIDEOS, Category.MUSIC, Category.FILES).map { it.key }

        /** Finds the paired PC on the current Wi-Fi.  Blocking. */
        fun connect(ctx: Context): ServerApi? {
            val settings = Settings(ctx)
            if (!settings.isPaired) return null
            val network = Discovery.wifiNetwork(ctx) ?: return null
            val ep = Discovery.find(ctx, settings, network) ?: return null
            settings.lastHost = ep.host
            return ServerApi(ep.host, ep.port, settings.fingerprint, "${settings.deviceId}.${settings.deviceKey}", network)
        }
    }

    private data class Entry(val path: String, val category: String, val size: Long, val mtime: Long,
                             val sha256: String, val smallSha: String?, val smallSize: Long,
                             val smallAvailable: Boolean)

    private val state = RestoreState(ctx)
    private val index = LocalIndex.get(ctx)
    private var restored = 0
    private var restoredBytes = 0L
    private var alreadyHere = 0
    private var failed = 0
    private var bytesDone = 0L
    private var bytesTotal = 0L
    private var filesDone = 0
    private var filesTotal = 0
    private var lastReport = 0L
    private val toScan = ArrayList<String>()

    private fun log(msg: String) = ActivityLog.add(ctx, msg)
    private fun checkCancelled() { if (cancelled()) throw CancelledException() }

    private fun report(phase: String, detail: String, force: Boolean = false) {
        val now = System.currentTimeMillis()
        if (force || now - lastReport > 500) {
            lastReport = now
            progress(Progress(phase, detail, filesDone, filesTotal, bytesDone, bytesTotal))
        }
    }

    /** Returns a one-line summary; throws on connection problems so the worker can retry. */
    fun run(): String {
        if (!running.compareAndSet(false, true)) return "A restore is already running"
        try {
            // a backup that was already running finishes its current file first
            var waited = 0
            while (BackupEngine.isRunning && waited++ < 120) { checkCancelled(); Thread.sleep(1000) }
            return runExclusive()
        } finally {
            running.set(false)
        }
    }

    private fun runExclusive(): String {
        progress(Progress("Looking for ${Settings(ctx).serverName}…"))
        val api = connect(ctx) ?: throw IOException("${Settings(ctx).serverName} is not reachable on this Wi-Fi")
        val entries = ArrayList<Entry>()
        if (request.picked) {
            val items = JSONArray(state.pickedFile.readText())
            for (i in 0 until items.length()) entries += entry(items.getJSONObject(i))
            log("Restoring ${count(entries.size, "file")} from ${request.sourceName}'s backup")
        } else {
            log("Restoring ${request.sourceName}'s backup")
            progress(Progress("Reading the backup's file list…"))
        }
        var after: String? = null
        if (!request.picked) do {
            checkCancelled()
            val page = api.restoreManifest(request.sourceId, request.categories, after, request.includeDeleted)
            val items = page.getJSONArray("items")
            for (i in 0 until items.length()) entries += entry(items.getJSONObject(i))
            after = if (page.isNull("next")) null else page.getString("next")
        } while (after != null)

        val files = entries.filter { it.category in FILE_CATEGORIES && !it.path.startsWith("exports/") && !it.path.startsWith("apps/") }
        val exports = entries.filter { it.path.startsWith("exports/") }
        val apps = entries.filter { it.category == Category.APPS.key && it.path.startsWith("apps/") }
        filesTotal = files.size
        bytesTotal = files.sumOf { downloadSize(it) } + exports.sumOf { it.size }

        if (files.isNotEmpty()) {
            if (!Permissions.hasStorage(ctx)) {
                log("Photos and files skipped: allow “All files access” first")
                failed += files.size
            } else {
                restoreFiles(api, files)
            }
        }
        restoreExports(api, exports)
        if (apps.isNotEmpty()) prepareApps(api, apps)

        val parts = mutableListOf<String>()
        if (restored > 0) parts += "Restored ${count(restored, "file")} (${formatBytes(restoredBytes)})"
        if (alreadyHere > 0) parts += "$alreadyHere ${if (alreadyHere == 1) "was" else "were"} already here"
        if (failed > 0) parts += "$failed could not be restored"
        val appsReady = state.pendingApps.length()
        if (appsReady > 0) parts += "$appsReady app${if (appsReady == 1) "" else "s"} ready to reinstall"
        val summary = if (parts.isEmpty()) "Nothing to restore"
            else parts.joinToString(" · ").replaceFirstChar { it.uppercase() }
        log(summary)
        return summary
    }

    private fun entry(o: JSONObject): Entry {
        val small = o.optJSONObject("small")
        return Entry(o.getString("path"), o.getString("category"), o.getLong("size"),
            (o.getDouble("mtime") * 1000).toLong(), o.getString("sha256"),
            small?.getString("sha256"), small?.optLong("size") ?: 0,
            small?.optBoolean("available", true) ?: false)
    }

    private fun count(n: Int, what: String) = "$n $what${if (n == 1) "" else "s"}"

    private fun useSmall(e: Entry) = request.smallVideos && e.category == Category.VIDEOS.key && e.smallSha != null &&
        e.smallAvailable
    private fun downloadSize(e: Entry) = if (useSmall(e)) e.smallSize else e.size

    /**
     * Downloads one file into [tmp] (continuing what is there) and compares its checksum. If it is wrong, the PC is
     * asked once more: it then checks its own copy, and sends another one (mirror drive) when that is damaged.
     */
    private fun fetch(api: ServerApi, path: String, small: Boolean, tmp: File, size: Long, sha: String,
                      onProgress: () -> Unit): Boolean {
        val before = bytesDone
        for (verify in listOf(false, true)) {
            if (tmp.length() > size) tmp.delete()
            bytesDone = before + tmp.length()
            if (!tmp.exists() || tmp.length() < size) {
                api.downloadRestoreFile(request.sourceId, path, small, tmp, verify, cancelled) { n -> bytesDone += n; onProgress() }
            }
            bytesDone = before + size
            if (tmp.length() == size && sha256File(tmp, cancelled) == sha) return true
            tmp.delete()
        }
        return false
    }

    /** Counts a file that couldn't be restored, and says why for the first few. */
    private fun fail(name: String, why: String?) {
        if (++failed <= 10) log("$name could not be restored: ${why ?: "unknown error"}")
    }

    // ----------------------------------------------------------------- files
    /** Where a backed-up phone path goes on this phone.  SD card files go to internal storage
     *  when that SD card isn't in this phone. */
    private fun target(phonePath: String): Pair<String, File>? {
        val volId = phonePath.substringBefore('/')
        val rest = phonePath.substringAfter('/', "")
        if (rest.isEmpty() || rest.split('/').any { it == ".." || it.isEmpty() }) return null
        val vols = Volumes.list(ctx)
        val vol = vols.firstOrNull { it.id == volId } ?: vols.first()
        return "${vol.id}/$rest" to File(vol.root, rest)
    }

    private fun restoreFiles(api: ServerApi, files: List<Entry>) {
        for (e in files) {
            checkCancelled()
            val small = useSmall(e)
            var wantSha = if (small) e.smallSha!! else e.sha256
            var wantSize = downloadSize(e)
            val t = target(e.path)
            if (t == null) { failed++; filesDone++; continue }
            var (phonePath, dest) = t
            report("Restoring files", dest.name)
            try {
                // A different file with this name: keep both. An earlier try of this restore may have done that already.
                var here: String? = null
                val names = otherNames(dest).iterator()
                while (dest.exists()) {
                    here = contentOf(dest, e)
                    if (here != null) break
                    dest = names.next()
                    phonePath = phonePath.substringBeforeLast('/') + "/" + dest.name
                }
                if (here != null) {
                    index.put(phonePath, e.category, dest.length(), dest.lastModified(), here, LocalIndex.STATE_HASHED)
                    alreadyHere++
                    filesDone++
                    bytesDone += wantSize
                    continue
                }
                val dir = dest.parentFile!!
                dir.mkdirs()
                needSpace(dir, wantSize)
                val tmp = File(dir, ".${dest.name}.homebound-part")
                val onProgress = { report("Restoring files", e.path.substringAfterLast('/')) }
                val before = bytesDone
                var ok = try {
                    fetch(api, e.path, small, tmp, wantSize, wantSha, onProgress)
                } catch (ex: ApiException) {
                    if (!small || ex.status == 401 || ex.status == 403) throw ex
                    false
                }
                if (!ok && small) { // the PC's small copy is lost or damaged, but it may still have the original
                    tmp.delete()
                    bytesDone = before
                    bytesTotal += e.size - wantSize
                    wantSha = e.sha256
                    wantSize = e.size
                    needSpace(dir, wantSize)
                    ok = fetch(api, e.path, false, tmp, wantSize, wantSha, onProgress)
                }
                if (!ok) {
                    fail(dest.name, "it arrived damaged, twice")
                } else {
                    if (!tmp.renameTo(dest)) throw IOException("cannot write ${dest.path}")
                    dest.setLastModified(e.mtime)
                    index.put(phonePath, e.category, dest.length(), dest.lastModified(), wantSha, LocalIndex.STATE_HASHED)
                    restored++
                    restoredBytes += wantSize
                    toScan += dest.absolutePath
                    if (toScan.size >= 200) flushScan()
                }
            } catch (ex: CancelledException) {
                throw ex
            } catch (ex: ApiException) {
                if (ex.status == 401 || ex.status == 403) throw ex
                fail(dest.name, ex.message)
            } catch (ex: IOException) {
                if (ex.message == "This phone is out of storage space") { log(ex.message!!); throw ex }
                // network trouble is rethrown so the whole restore resumes later
                if (ex !is java.io.FileNotFoundException) throw ex
                failed++
            }
            filesDone++
        }
        flushScan()
        report("Restoring files", "", force = true)
    }

    private fun needSpace(dir: File, size: Long) {
        if (dir.usableSpace < size + 256L * 1024 * 1024) throw IOException("This phone is out of storage space")
    }

    /** Checksum of [f] if it is this file from the backup, as the original or as its phone-sized copy. */
    private fun contentOf(f: File, e: Entry): String? {
        if (f.length() != e.size && (e.smallSha == null || f.length() != e.smallSize)) return null
        return sha256File(f, cancelled).takeIf { it == e.sha256 || it == e.smallSha }
    }

    private fun otherNames(f: File): Sequence<File> {
        val stem = f.nameWithoutExtension
        val ext = f.extension.let { if (it.isEmpty()) "" else ".$it" }
        return generateSequence(1) { it + 1 }.map { File(f.parentFile, "$stem (restored${if (it > 1) " $it" else ""})$ext") }
    }

    private fun flushScan() {
        if (toScan.isEmpty()) return
        MediaScannerConnection.scanFile(ctx, toScan.toTypedArray(), null, null)
        toScan.clear()
    }

    // --------------------------------------------------------------- exports
    private fun restoreExports(api: ServerApi, exports: List<Entry>) {
        val wanted = mapOf(
            "exports/calls.xml" to RestoreState.STEP_CALLS,
            "exports/calendar.ics" to RestoreState.STEP_CALENDAR,
            "exports/contacts.vcf" to RestoreState.STEP_CONTACTS,
            "exports/sms.xml" to RestoreState.STEP_MESSAGES,
        )
        for (e in exports) {
            val step = wanted[e.path] ?: continue
            checkCancelled()
            report("Getting messages, contacts and calendar", e.path.substringAfter('/'), force = true)
            val dest = state.stepFile(step)
            val tmp = File(dest.path + ".part")
            tmp.delete()
            try {
                if (!fetch(api, e.path, false, tmp, e.size, e.sha256) {}) {
                    fail(e.path.substringAfter('/'), "it arrived damaged, twice")
                    continue
                }
            } catch (ex: ApiException) { // one lost list must not stop the others
                if (ex.status == 401 || ex.status == 403) throw ex
                fail(e.path.substringAfter('/'), ex.message)
                continue
            }
            tmp.renameTo(dest)
            if (dest.length() == 0L) state.markDone(step, "Nothing in the backup")
        }
        // These two need no confirmation from the user, only the permission.
        if (state.isPending(RestoreState.STEP_CALLS) && granted(Manifest.permission.WRITE_CALL_LOG)) {
            report("Restoring the call log", "", force = true)
            state.markDone(RestoreState.STEP_CALLS, CallLogRestore.restore(ctx, state.stepFile(RestoreState.STEP_CALLS)))
        }
        if (state.isPending(RestoreState.STEP_CALENDAR) && granted(Manifest.permission.WRITE_CALENDAR) &&
            granted(Manifest.permission.READ_CALENDAR)) {
            report("Restoring the calendar", "", force = true)
            state.markDone(RestoreState.STEP_CALENDAR, CalendarRestore.restore(ctx, state.stepFile(RestoreState.STEP_CALENDAR)))
        }
    }

    private fun granted(p: String) = Permissions.granted(ctx, p)

    // ------------------------------------------------------------------ apps
    /** Downloads the APKs of apps that aren't installed here (or are older here) for the install step. */
    @Suppress("DEPRECATION")
    private fun prepareApps(api: ServerApi, apps: List<Entry>) {
        val listEntry = apps.firstOrNull { it.path == "apps/apps.json" } ?: return
        val listFile = state.stepFile(RestoreState.STEP_APPS)
        report("Getting the app list", "", force = true)
        listFile.delete()
        try {
            if (!fetch(api, listEntry.path, false, listFile, listEntry.size, listEntry.sha256) {}) {
                fail("The app list", "it arrived damaged, twice")
                return
            }
        } catch (ex: ApiException) {
            if (ex.status == 401 || ex.status == 403) throw ex
            fail("The app list", ex.message)
            return
        }
        val list = runCatching { JSONArray(listFile.readText()) }.getOrElse { return }
        val apkEntries = apps.filter { it.path != "apps/apps.json" }.groupBy { it.path.split('/')[1] }
        val pm = ctx.packageManager
        val pending = JSONArray()
        val todo = ArrayList<Pair<JSONObject, List<Entry>>>()
        for (i in 0 until list.length()) {
            val app = list.getJSONObject(i)
            val pkg = app.getString("package")
            val files = apkEntries[pkg] ?: continue        // system app or APK not backed up
            if (pkg == ctx.packageName || app.optBoolean("system")) continue
            val installed = runCatching {
                val pi = if (Build.VERSION.SDK_INT >= 33) pm.getPackageInfo(pkg, PackageManager.PackageInfoFlags.of(0))
                else pm.getPackageInfo(pkg, 0)
                if (Build.VERSION.SDK_INT >= 28) pi.longVersionCode else pi.versionCode.toLong()
            }.getOrNull()
            if (installed != null && installed >= app.optLong("version_code")) continue
            todo += app to files
        }
        bytesTotal += todo.sumOf { (_, f) -> f.sumOf { it.size } }
        for ((app, files) in todo) {
            checkCancelled()
            val pkg = app.getString("package")
            val label = app.optString("label", pkg)
            val dir = File(state.dir, "apps/$pkg").apply { mkdirs() }
            val apks = ArrayList<File>()
            try {
                for (f in files) {
                    report("Getting apps", label)
                    val dest = File(dir, f.path.substringAfterLast('/'))
                    if (!fetch(api, f.path, false, dest, f.size, f.sha256) { report("Getting apps", label) })
                        throw ApiException(0, "damaged", "it arrived damaged, twice")
                    apks += dest
                }
                pending.put(state.appEntry(pkg, label, apks))
            } catch (e: ApiException) {
                if (e.status == 401 || e.status == 403) throw e
                dir.deleteRecursively()
                fail(label, e.message)
            }
        }
        state.pendingApps = pending
        if (pending.length() == 0) state.markDone(RestoreState.STEP_APPS, "All apps are already installed")
    }
}
