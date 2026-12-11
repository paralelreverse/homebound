package io.github.homebound.backup

import android.content.Context
import android.media.MediaScannerConnection
import io.github.homebound.data.ActivityLog
import io.github.homebound.data.Category
import io.github.homebound.data.LocalIndex
import io.github.homebound.data.Settings
import io.github.homebound.net.ApiException
import io.github.homebound.net.Discovery
import io.github.homebound.net.ServerApi
import io.github.homebound.util.Permissions
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicBoolean

data class Progress(
    val phase: String, val detail: String = "", val done: Int = 0, val total: Int = 0,
    val bytesDone: Long = 0, val bytesTotal: Long = 0,
)

data class Outcome(val reachedServer: Boolean, val summary: String, val changed: Boolean = false,
                   val error: String? = null)

class CancelledException : IOException("cancelled")

fun formatBytes(n: Long): String = when {
    n >= 1_000_000_000 -> "%.1f GB".format(n / 1e9)
    n >= 1_000_000 -> "%.0f MB".format(n / 1e6)
    n >= 1_000 -> "%.0f KB".format(n / 1e3)
    else -> "$n B"
}

fun sha256File(file: File, cancelled: () -> Boolean = { false }): String {
    val md = MessageDigest.getInstance("SHA-256")
    FileInputStream(file).use { input ->
        val buf = ByteArray(1 shl 20)
        while (true) {
            if (cancelled()) throw CancelledException()
            val n = input.read(buf)
            if (n < 0) break
            md.update(buf, 0, n)
        }
    }
    return md.digest().joinToString("") { "%02x".format(it) }
}

/**
 * One backup run.  Blocking: call it from a background thread (the worker does).
 *
 *  1. find the paired PC on the current Wi-Fi (fails quietly when not at home)
 *  2. export messages / call log / contacts / calendar / app list
 *  3. scan storage; skip what the local index says is unchanged
 *  4. hash the rest, ask the PC which ones it already has, upload the others (resumable)
 *  5. tell the PC which files disappeared from the phone (it keeps them)
 *  6. fetch 1080p copies of large videos the PC has finished and swap them in
 */
class BackupEngine(
    private val ctx: Context,
    private val manual: Boolean,
    private val cancelled: () -> Boolean,
    private val progress: (Progress) -> Unit,
) {
    companion object {
        private val running = AtomicBoolean(false)
        val isRunning get() = running.get()
        private const val VIDEO_WAIT_MS = 30 * 60 * 1000L
    }

    private val settings = Settings(ctx)
    private val index = LocalIndex.get(ctx)
    private var uploadedFiles = 0
    private var uploadedBytes = 0L
    private var checkedFiles = 0
    private var failedFiles = 0
    private var replacedVideos = 0
    private var freedBytes = 0L
    private var lastProgressAt = 0L

    private fun log(msg: String) = ActivityLog.add(ctx, msg)

    private fun checkCancelled() {
        if (cancelled()) throw CancelledException()
    }

    fun run(onServerFound: () -> Unit): Outcome {
        if (io.github.homebound.restore.RestoreEngine.isRunning) return Outcome(false, "Restoring a backup")
        if (!running.compareAndSet(false, true)) return Outcome(false, "A backup is already running")
        try {
            return runExclusive(onServerFound)
        } finally {
            running.set(false)
        }
    }

    private fun runExclusive(onServerFound: () -> Unit): Outcome {
        if (!settings.isPaired) return Outcome(false, "Not paired")
        progress(Progress("Looking for ${settings.serverName}…"))
        val network = Discovery.wifiNetwork(ctx) ?: return Outcome(false, "Not connected to Wi-Fi")
        val ep = Discovery.find(ctx, settings, network)
            ?: return Outcome(false, "${settings.serverName} is not on this network")
        settings.lastHost = ep.host
        onServerFound()
        val api = ServerApi(ep.host, ep.port, settings.fingerprint, "${settings.deviceId}.${settings.deviceKey}", network)
        var status = "ok"
        var error: String? = null
        try {
            val start = api.sessionStart(settings.replaceVideos, manual)
            log("Home! Connected to ${settings.serverName} (${ep.host})")
            if (start.optInt("locations_online", 1) == 0) {
                throw ApiException(507, "storage_unavailable",
                    "${settings.serverName} has no backup drive available (not configured or not mounted)")
            }
            val enabled = Category.entries.filter { settings.isEnabled(it) }.toSet()

            progress(Progress("Exporting messages, call log, contacts…"))
            val exports = Exporters.run(ctx, enabled, ::log)
            checkCancelled()

            progress(Progress("Looking for new files…"))
            val storageOk = Permissions.hasStorage(ctx)
            if (!storageOk) log("Files skipped: allow “All files access” in the app")
            val files = if (storageOk) Scanner.scan(ctx, enabled, settings.includeHidden, cancelled) else emptyList()
            checkCancelled()

            backUp(api, exports + files)
            if (storageOk && files.isNotEmpty()) reportDeleted(api, files, enabled)
            if (settings.replaceVideos && storageOk) swapVideos(api)
        } catch (e: CancelledException) {
            status = "interrupted"
            error = "Interrupted"
        } catch (e: ApiException) {
            status = "error: ${e.message}"
            error = if (e.status == 401) "This phone is no longer paired with ${settings.serverName}. Pair it again."
            else e.message
        } catch (e: IOException) {
            status = "connection lost"
            error = "Connection lost (${e.message})"
        } finally {
            val stats = JSONObject().put("uploaded_files", uploadedFiles).put("uploaded_bytes", uploadedBytes)
                .put("checked_files", checkedFiles).put("failed_files", failedFiles)
                .put("videos_replaced", replacedVideos).put("freed_bytes", freedBytes)
            runCatching { api.sessionFinish(status, stats) }
        }
        val parts = mutableListOf<String>()
        if (uploadedFiles > 0) parts += "$uploadedFiles new files (${formatBytes(uploadedBytes)})"
        if (replacedVideos > 0) parts += "$replacedVideos videos shrunk, ${formatBytes(freedBytes)} freed"
        if (failedFiles > 0) parts += "$failedFiles files could not be read"
        val summary = when {
            error != null -> error
            parts.isEmpty() -> "Everything is backed up"
            else -> "Backed up " + parts.joinToString(" · ")
        }
        log(summary)
        if (error == null) settings.lastBackup = System.currentTimeMillis()
        settings.lastResult = summary
        return Outcome(true, summary, uploadedFiles > 0 || replacedVideos > 0, error)
    }

    private fun report(p: Progress, force: Boolean = false) {
        val now = System.currentTimeMillis()
        if (force || now - lastProgressAt > 500) {
            lastProgressAt = now
            progress(p)
        }
    }

    // --------------------------------------------------------------- upload
    private fun backUp(api: ServerApi, items: List<Item>) {
        val todo = items.filter { !index.isBackedUp(it.path, it.size, it.mtime) }
        if (todo.isEmpty()) return
        val totalBytes = todo.sumOf { it.size }
        var bytesDone = 0L
        var done = 0
        fun p(detail: String) = Progress("Backing up", detail, done, todo.size, bytesDone, totalBytes)

        for (batch in todo.chunked(64)) {
            checkCancelled()
            val hashed = ArrayList<Pair<Item, String>>()
            for (item in batch) {
                checkCancelled()
                report(p("Checking ${item.file.name}"))
                try {
                    val sha = index.cachedHash(item.path, item.size, item.mtime)
                        ?: sha256File(item.file, cancelled).also {
                            index.put(item.path, item.category.key, item.size, item.mtime, it, LocalIndex.STATE_HASHED)
                        }
                    hashed += item to sha
                } catch (e: CancelledException) {
                    throw e
                } catch (e: IOException) {
                    failedFiles++
                    done++
                    bytesDone += item.size
                }
            }
            val answers = api.check(hashed.map { (it, sha) -> ServerApi.Check(it.path, sha, it.size, it.category.key) })
            for ((item, sha) in hashed) {
                checkCancelled()
                checkedFiles++
                when (answers[item.path]) {
                    "have" -> index.put(item.path, item.category.key, item.size, item.mtime, sha, LocalIndex.STATE_BACKED_UP)
                    "need" -> {
                        val before = bytesDone
                        val ok = upload(api, item, sha) { n ->
                            bytesDone += n
                            report(p(item.file.name))
                        }
                        bytesDone = before + item.size
                        if (ok) {
                            index.put(item.path, item.category.key, item.size, item.mtime, sha, LocalIndex.STATE_BACKED_UP)
                            uploadedFiles++
                            uploadedBytes += item.size
                        } else {
                            failedFiles++
                        }
                    }
                    else -> failedFiles++
                }
                done++
                if (answers[item.path] != "need") bytesDone += item.size
                report(p(item.file.name))
            }
        }
        report(p(""), force = true)
    }

    /** Resumable upload of one file.  Returns false if the file changed while we were reading it. */
    private fun upload(api: ServerApi, item: Item, sha: String, onBytes: (Long) -> Unit): Boolean {
        fun unchanged() = item.file.exists() && item.file.length() == item.size && item.file.lastModified() == item.mtime
        if (!unchanged()) return false
        var (id, offset) = api.createUpload(item.path, item.category.key, item.size, item.mtime, sha)
        var failures = 0
        while (offset < item.size) {
            checkCancelled()
            try {
                offset = api.uploadData(id, item.file, offset, item.size - offset, cancelled, onBytes)
            } catch (e: ApiException) {
                if (e.status == 409 && e.body?.has("offset") == true) offset = e.body.getLong("offset")
                else throw e
            } catch (e: IOException) {
                if (cancelled()) throw CancelledException()
                if (!unchanged()) return false
                if (++failures > 3) throw e
                Thread.sleep(2000L * failures)
                offset = api.uploadOffset(id)
            }
        }
        return try {
            api.completeUpload(id)
            true
        } catch (e: ApiException) {
            if (e.status == 422) false else throw e // 422: content changed during upload, try next time
        }
    }

    // ------------------------------------------------------------- deletions
    private fun reportDeleted(api: ServerApi, files: List<Item>, enabled: Set<Category>) {
        val cats = enabled.filter { it in setOf(Category.PHOTOS, Category.VIDEOS, Category.MUSIC, Category.FILES) }
            .map { it.key }.toSet()
        val mounted = Volumes.list(ctx).map { it.id + "/" }
        val seen = files.mapTo(HashSet()) { it.path }
        val missing = index.missingFrom(seen, cats).filter { p -> mounted.any { p.startsWith(it) } }
        if (missing.isEmpty()) return
        missing.chunked(1000).forEach { api.reportDeleted(it) }
        index.remove(missing)
    }

    // ----------------------------------------------------------- video swap
    private fun swapVideos(api: ServerApi) {
        val deadline = System.currentTimeMillis() + VIDEO_WAIT_MS
        val handled = HashSet<String>()
        while (true) {
            checkCancelled()
            val t = api.transcodes()
            val items = t.getJSONArray("items")
            var didSomething = false
            for (i in 0 until items.length()) {
                val it = items.getJSONObject(i)
                val sha = it.getString("orig_sha256")
                if (!handled.add(sha)) continue
                didSomething = true
                try {
                    swapOne(api, it)
                } catch (e: CancelledException) {
                    throw e
                } catch (e: ApiException) {
                    throw e
                } catch (e: IOException) {
                    log("Could not swap ${it.getString("path").substringAfterLast('/')}: ${e.message}")
                }
            }
            val pending = t.optInt("pending", 0)
            if (pending == 0 || System.currentTimeMillis() > deadline) return
            if (!didSomething) {
                report(Progress("Waiting for the PC", "Making phone-sized copies of $pending video(s)…"), force = true)
                repeat(10) { checkCancelled(); Thread.sleep(1000) }
            }
        }
    }

    private fun swapOne(api: ServerApi, job: JSONObject) {
        val path = job.getString("path")
        val sha = job.getString("orig_sha256")
        val outSha = job.getString("out_sha256")
        val outSize = job.getLong("out_size")
        val origSize = job.optLong("orig_size")
        val file = Volumes.fileFor(ctx, path) ?: return            // SD card not inserted: later
        if (!file.exists()) {
            api.transcodeDiscard(sha)                               // deleted on the phone meanwhile
            return
        }
        val entry = index.get(path)
        val sameAsBackedUp = entry != null && entry.sha256 == sha && entry.size == file.length() &&
            entry.mtime == file.lastModified()
        if (!sameAsBackedUp && sha256File(file, cancelled) != sha) {
            api.transcodeDiscard(sha)                               // the video was edited after the backup
            return
        }
        val keepDays = settings.replaceAfterDays
        if (keepDays > 0 && System.currentTimeMillis() - file.lastModified() < keepDays * 86_400_000L) return
        val dir = file.parentFile ?: return
        if (dir.usableSpace < outSize + 64L * 1024 * 1024) {
            log("Not enough free space to swap ${file.name}")
            return
        }

        val tmp = File(dir, ".${file.name}.homebound-part")
        report(Progress("Getting small copies of videos", file.name, 0, 0, 0, outSize), force = true)
        var got = if (tmp.exists()) tmp.length() else 0L
        api.downloadTranscode(sha, tmp, cancelled) { n ->
            got += n
            report(Progress("Getting small copies of videos", file.name, 0, 0, got, outSize))
        }
        if (tmp.length() != outSize || sha256File(tmp, cancelled) != outSha) {
            tmp.delete()
            log("Small copy of ${file.name} was damaged in transfer; will retry")
            return
        }
        val mtime = file.lastModified()
        if (!tmp.renameTo(file)) {
            FileInputStream(tmp).use { input ->
                FileOutputStream(file).use { out -> input.copyTo(out, 1 shl 20); out.fd.sync() }
            }
            tmp.delete()
        }
        file.setLastModified(mtime)
        MediaScannerConnection.scanFile(ctx, arrayOf(file.absolutePath), null, null)
        index.put(path, Category.VIDEOS.key, file.length(), file.lastModified(), outSha, LocalIndex.STATE_REPLACED, sha)
        api.transcodeReplaced(sha)
        replacedVideos++
        freedBytes += (origSize - outSize).coerceAtLeast(0)
        log("${file.name}: kept the original on the PC, phone now has the small copy " +
            "(${formatBytes(origSize)} → ${formatBytes(outSize)})")
    }
}
